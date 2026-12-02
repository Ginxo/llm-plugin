"""Grupo «almacen» (pasos alm.1–alm.5) de `dev/e2e_h4.py`: el almacén del MCP en S3 con cifrado por organización.

Fase 2 (#67 y #69; contrato `02-arquitectura/contrato-fase-2-almacen.md`). Contra la pila de desarrollo con SeaweedFS
(bucket `baas-dev-mcp`, versionado) y el MCP con `BAAS_S3_BUCKET`:

  alm.1 una organización nueva va a S3: escribir (un documento en dos versiones, una skill con un script y un binario),
        leer (contenido y `sha256`), buscar (la versión vigente sí, la anterior no), subir por trozos con el plugin
        (`transfer.upload`, más de un trozo) y leer por rangos (`baas_read_chunk` a caballo de los trozos cifrados de
        64 KiB y del final) y entero (`transfer.download`). Sale un tenant nuevo en el bucket (`snap/0…0`, diario,
        objetos y clave de datos) y nada en el Volume.
  alm.2 ningún objeto del bucket (todas las versiones, con el versionado activo) contiene en claro el texto, las rutas
        ni los centinelas de alm.1, enteros ni por partes reconocibles (ventanas de 24 bytes, escapes de JSON, base64
        en las tres alineaciones). Cada objeto de `global/` y `tenants/` tiene la forma del contrato (§1 a §3: clave,
        cabecera `BAAS` v1, tamaño coherente con los trozos, sin zstd en claro, entropía alta). El buscador se
        comprueba antes en memoria y con un objeto en claro propio (`e2e-control/`, solo en una versión NO vigente)
        que tiene que encontrar; después se borra con sus versiones.
  alm.3 migrar una organización sembrada en el Volume (copia de `dev-data/orgs/demo` del MCP en `orgs/<slug>`, más
        un documento con historia, un fichero subido por trozos y una carga a medias) con
        `<motor> exec … baas-mcp migrate --org <slug>`: el `sha256` de cada fichero coincide antes y después,
        `--verify` no da diferencias, el MCP en marcha la sirve desde S3 sin reiniciar (lectura y escritura con el
        plugin), la carga a medias recibe `upload.unknown` y `--cleanup` retira `orgs/.migrated/<slug>`.
  alm.4 un MCP aparte (otro contenedor de la misma imagen, red, entorno y clave, con su propio `/data`, un volumen
        anónimo que se borra con él, el disco local dentro y `BAAS_LOCAL_CAPACITY_BYTES` de 64 MiB): una carga de
        60 MiB recibe `STORAGE_FULL` y el plugin muestra el mensaje del contrato (§6); una de 16 MiB empieza; el MCP
        de la pila empieza la de 60 MiB (control). El MCP de la pila no se toca: los demás grupos no lo notan.
  alm.5 sin la clave maestra (quitada del volumen `mcp-keys`) y con otra clave, el MCP reiniciado no atiende
        (`/healthz` 503, el plugin recibe `UNAVAILABLE`) y no crea ningún objeto; con la clave (keys-init de la pila,
        en un `finally`) vuelve y lo escrito antes sigue ahí. El host no se toca: la clave de desarrollo de
        `BAAS_DEV_KEYS_DIR` es la que restaura keys-init.

Cada paso crea su organización (`alm-<ejecución>-<paso>`; la de alm.1 la elimina alm.2, que la usa). alm.1 y alm.2 no
miran dentro de los contenedores (el bucket se lee por el puerto publicado de SeaweedFS, `--s3-url`); alm.3–alm.5, sí.
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import hmac
import json
import math
import re
import secrets
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import e2e_uso
from e2e_h2 import StepError, check

from baas_plugin import transfer
from baas_plugin.errors import McpToolError
from baas_plugin.mcp_client import McpClient

if TYPE_CHECKING:
    from e2e_h2 import Runner
    from e2e_h4 import E2EH4

MIB = 1024 * 1024
# Usuario de administración del S3 local de desarrollo (env/dev/seaweedfs-s3.json de deploy): valores de PRUEBA
DEV_S3_KEY = "baas-dev-admin-key"
DEV_S3_SECRET = "baas-dev-admin-secret"  # noqa: S105 (público, solo para la pila de desarrollo)
# Contrato §6: el mensaje de STORAGE_FULL en español (el idioma por defecto del MCP)
STORAGE_FULL_ES = (
    "El almacenamiento temporal del servidor está lleno; la operación no se ha realizado. Inténtalo de nuevo más "
    "tarde o avisa a tu administrador."
)
# Contrato §2 y §3: formato de los objetos
HEADER_LEN = 38
MAGIC = b"BAAS"
KEY_MAGIC = b"BAASK"
KEY_BLOB_LEN = 5 + 8 + 12 + 32 + 16  # magia, key_id, nonce, clave cifrada y etiqueta
TAG_LEN = 16
CHUNK = 65536
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
ENTROPY_MIN_BYTES = 4096  # por debajo, la entropía de 256 símbolos no es fiable
ENTROPY_MIN = 7.5  # bits por byte: lo cifrado ronda 7,95; un JSON o un texto, 5
KEY_KINDS = (
    ("names", re.compile(r"global/names-[1-9][0-9]*")),
    ("dek", re.compile(r"tenants/[0-9a-f]{32}/keys/knowledge-[1-9][0-9]*")),
    ("log", re.compile(r"tenants/[0-9a-f]{32}/log/[0-9]{20}")),
    ("snap", re.compile(r"tenants/[0-9a-f]{32}/snap/[0-9]{20}")),
    ("obj", re.compile(r"tenants/[0-9a-f]{32}/obj/[0-9a-f]{32}")),
)
SNAP0 = "snap/" + "0" * 20
CONTROL_PREFIX = "e2e-control/"  # el objeto en claro del control positivo de alm.2 (se borra al acabar)
# Fragmentos reconocibles de un texto: `WINDOW` caracteres cada `STRIDE`, de modo que cualquier trozo del texto de
# `WINDOW + STRIDE - 1` caracteres o más contiene uno entero
WINDOW = 24
STRIDE = 8
# alm.1: el fichero grande (más de un trozo del plugin, de 8 MiB, y sin comprimir: pasa de 1 MiB) y las lecturas por
# rangos (inicio, longitud): a caballo de dos trozos cifrados, cinco trozos seguidos, el trozo del plugin y el final
BIG_SIZE = 10 * MIB + 12345
RANGES = ((CHUNK - 10, 20), (5 * CHUNK + 123, 300_000), (8 * MIB - 3, 6), (BIG_SIZE - 50, 1000))
# alm.3: lo que se siembra en el Volume (una organización de `dev-data` del MCP) y el fichero que se sube por trozos
SEED_SOURCE = "demo"
MIGRATE_UPLOAD_SIZE = 3 * MIB + 77
# alm.4: capacidad del MCP aparte y las dos cargas (la que cabe y la que dejaría menos del 10 % libre)
CAPACITY = 64 * MIB
FITS = 16 * MIB
TOO_BIG = 60 * MIB
# alm.5: lo que se espera con el MCP sin clave antes de mirar si creó algo
NO_KEY_SETTLE = 5.0


# --- utilidades puras ----------------------------------------------------------------------------


def key_kind(key: str) -> str | None:
    """Qué es un objeto del bucket por su clave (contrato §1): `names`, `dek`, `log`, `snap`, `obj` o `None`."""
    return next((kind for kind, pattern in KEY_KINDS if pattern.fullmatch(key)), None)


def tenant_of(key: str) -> str | None:
    m = re.fullmatch(r"tenants/([0-9a-f]{32})/.+", key)
    return m.group(1) if m else None


def entropy(data: bytes) -> float:
    """Entropía de Shannon de los bytes (bits por byte)."""
    if not data:
        return 0.0
    counts = [0] * 256
    for b in data:
        counts[b] += 1
    total = len(data)
    return -sum(c / total * math.log2(c / total) for c in counts if c)


@dataclass(frozen=True)
class Header:
    version: int
    dek_version: int
    flags: int
    chunk_size: int
    plain_size: int


def parse_header(data: bytes) -> Header | None:
    """La cabecera de un objeto cifrado (contrato §2), o `None` si no empieza por `BAAS` y no mide 38 B."""
    if len(data) < HEADER_LEN or data[:4] != MAGIC:
        return None
    return Header(
        version=data[4],
        dek_version=int.from_bytes(data[5:9], "big"),
        flags=data[9],
        chunk_size=int.from_bytes(data[10:14], "big"),
        plain_size=int.from_bytes(data[14:22], "big"),
    )


def encrypted_size(plain_size: int, chunk_size: int = CHUNK) -> int:
    """Contrato §2: `38 + plain_size + 16 × max(1, ceil(plain_size / chunk_size))`."""
    return HEADER_LEN + plain_size + TAG_LEN * max(1, math.ceil(plain_size / chunk_size))


def object_problems(key: str, data: bytes) -> list[str]:
    """Lo que impide dar por cifrado un objeto de `global/` o `tenants/` (contrato §1 a §4)."""
    kind = key_kind(key)
    if kind is None:
        return [f"{key}: clave fuera del contrato §1 (¿una ruta o un nombre en claro?)"]
    if kind in ("names", "dek"):
        if len(data) != KEY_BLOB_LEN or not data.startswith(KEY_MAGIC):
            return [f"{key}: no es una clave envuelta (BAASK, {KEY_BLOB_LEN} B); mide {len(data)} B"]
        return []
    header = parse_header(data)
    if header is None:
        return [f"{key}: sin la cabecera BAAS de 38 B (empieza por {data[:8]!r})"]
    problems = []
    if header.version != 1 or header.dek_version < 1 or header.flags & ~1 or header.chunk_size != CHUNK:
        problems.append(f"{key}: cabecera no válida {header}")
    elif len(data) != encrypted_size(header.plain_size, header.chunk_size):
        problems.append(
            f"{key}: mide {len(data)} B y su cabecera dice {header.plain_size} B en claro "
            f"(se esperaban {encrypted_size(header.plain_size, header.chunk_size)} B cifrados)"
        )
    if kind in ("log", "snap") and not header.flags & 1:
        problems.append(f"{key}: el diario y la foto van siempre comprimidos (flags = {header.flags})")
    if data[HEADER_LEN : HEADER_LEN + 4] == ZSTD_MAGIC:
        problems.append(f"{key}: el cuerpo es un zstd en claro (comprimido y sin cifrar)")
    body = data[HEADER_LEN:]
    if len(body) >= ENTROPY_MIN_BYTES and (bits := entropy(body)) < ENTROPY_MIN:
        problems.append(f"{key}: entropía de {bits:.2f} bits/byte (lo cifrado ronda 8): parece en claro")
    return problems


def _windows(text: str) -> list[str]:
    """Fragmentos de `WINDOW` caracteres cada `STRIDE` y el del final: cualquier trozo de `WINDOW + STRIDE - 1`
    caracteres seguidos del texto contiene uno entero."""
    if len(text) < 2 * WINDOW:
        return []
    starts = [*range(0, len(text) - WINDOW + 1, STRIDE), len(text) - WINDOW]
    return list(dict.fromkeys(text[i : i + WINDOW] for i in starts))


def _base64_forms(raw: bytes) -> list[bytes]:
    """`raw` en base64 tal como aparecería dentro de un base64 mayor, empiece donde empiece (tres alineaciones)."""
    out = []
    for skip in range(3):
        part = raw[skip:]
        part = part[: len(part) - len(part) % 3]
        if len(part) >= 18:
            out.append(base64.b64encode(part))
    return out


def text_needles(label: str, text: str) -> dict[str, bytes]:
    """Lo que delataría `text` en claro: entero (UTF-8, con escapes de JSON y en base64) y por fragmentos."""
    out = {f"{label}": text.encode()}
    escaped = json.dumps(text)[1:-1]
    if escaped != text:
        out[f"{label} (escapes de JSON)"] = escaped.encode()
    for i, form in enumerate(_base64_forms(text.encode()), 1):
        out[f"{label} (base64 {i})"] = form
    for i, window in enumerate(_windows(text), 1):
        out[f"{label} (fragmento {i})"] = window.encode()
    return out


def path_needles(path: str, nonce: str) -> dict[str, bytes]:
    """Una ruta: entera, codificada como en una URL y cada componente que lleva la ejecución (los genéricos, como
    `knowledge`, aparecen en las claves del contrato y no delatan nada)."""
    out = {f"ruta {path}": path.encode()}
    quoted = urllib.parse.quote(path)
    if quoted != path:
        out[f"ruta {path} (URL)"] = quoted.encode()
    for part in path.split("/"):
        if nonce in part:
            out[f"componente «{part}»"] = part.encode()
            stem = part.rsplit(".", 1)[0]
            if stem != part:
                out[f"componente «{stem}»"] = stem.encode()
    return out


def find_needles(data: bytes, needles: dict[str, bytes]) -> list[str]:
    """Las etiquetas de los `needles` que aparecen en `data`."""
    return [label for label, needle in needles.items() if needle and needle in data]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def failure_codes(exc: McpToolError) -> list[str]:
    """Los `code` de `failures[]` de un `INVALID_ARGUMENT` de `baas_write_files`."""
    failures = exc.payload.get("failures") if isinstance(exc.payload, dict) else None
    return [str(f.get("code")) for f in failures or [] if isinstance(f, dict)]


# --- S3 (SigV4 a mano, solo biblioteca estándar) --------------------------------------------------


@dataclass(frozen=True)
class S3Version:
    key: str
    version_id: str
    latest: bool
    size: int


@dataclass
class S3Reply:
    status: int
    headers: dict[str, str]
    body: bytes


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


class S3:
    """Lo justo de S3 para mirar el bucket del MCP desde el equipo (el puerto publicado de SeaweedFS en 127.0.0.1)."""

    def __init__(self, url: str, bucket: str, region: str, key_id: str, secret: str, timeout: float = 60) -> None:
        self.url, self.bucket, self.region = url.rstrip("/"), bucket, region
        self._key_id, self._secret, self.timeout = key_id, secret, timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method: str, key: str = "", params: dict[str, str] | None = None, body: bytes = b"") -> S3Reply:
        params = params or {}
        path = f"/{self.bucket}/" + urllib.parse.quote(key, safe="/-_.~")
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
        query = "&".join(
            f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
            for k, v in sorted(params.items())
        )
        payload = hashlib.sha256(body).hexdigest()
        host = urllib.parse.urlsplit(self.url).netloc
        headers = {"host": host, "x-amz-content-sha256": payload, "x-amz-date": amz_date}
        signed = ";".join(sorted(headers))
        canonical = "\n".join(
            [method, path, query, "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)), signed, payload]
        )
        scope = f"{day}/{self.region}/s3/aws4_request"
        to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
        k = _sign(_sign(_sign(_sign(f"AWS4{self._secret}".encode(), day), self.region), "s3"), "aws4_request")
        signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
        req = urllib.request.Request(  # noqa: S310 (S3 local de la pila de desarrollo)
            f"{self.url}{path}" + (f"?{query}" if query else ""), data=body or None, method=method
        )
        req.add_header("x-amz-content-sha256", payload)
        req.add_header("x-amz-date", amz_date)
        req.add_header(
            "Authorization",
            f"AWS4-HMAC-SHA256 Credential={self._key_id}/{scope}, SignedHeaders={signed}, Signature={signature}",
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as res:
                return S3Reply(res.status, {k.lower(): v for k, v in res.headers.items()}, res.read())
        except urllib.error.HTTPError as exc:
            return S3Reply(exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read() or b"")
        except OSError as exc:
            raise StepError(f"S3 en {self.url} no responde ({type(exc).__name__}: {exc}); ¿--s3-url?") from None

    def _ok(self, reply: S3Reply, what: str) -> S3Reply:
        if not 200 <= reply.status < 300:
            raise StepError(f"S3 {what} → HTTP {reply.status}: {reply.body[:200]!r}")
        return reply

    def versioning(self) -> str:
        """`Enabled`, `Suspended` o `""` (nunca activado)."""
        root = ET.fromstring(self._ok(self.request("GET", params={"versioning": ""}), "GET ?versioning").body)  # noqa: S314
        return next((el.text or "" for el in root.iter() if _local(el.tag) == "Status"), "")

    def list_keys(self, prefix: str = "") -> list[str]:
        """Las claves vigentes bajo `prefix` (ListObjectsV2, todas las páginas)."""
        keys: list[str] = []
        token = None
        while True:
            params = {"list-type": "2", "prefix": prefix, "max-keys": "1000"}
            if token:
                params["continuation-token"] = token
            root = ET.fromstring(self._ok(self.request("GET", params=params), "ListObjectsV2").body)  # noqa: S314
            for el in root:
                if _local(el.tag) == "Contents":
                    keys += [c.text or "" for c in el if _local(c.tag) == "Key"]
            truncated = next((el.text for el in root if _local(el.tag) == "IsTruncated"), "false")
            token = next((el.text for el in root if _local(el.tag) == "NextContinuationToken"), None)
            if truncated != "true" or not token:
                return keys

    def list_versions(self, prefix: str = "") -> list[S3Version]:
        """Todas las versiones (no las marcas de borrado) bajo `prefix` (ListObjectVersions, todas las páginas)."""
        out: list[S3Version] = []
        markers: dict[str, str] = {}
        while True:
            params = {"versions": "", "prefix": prefix, "max-keys": "1000", **markers}
            root = ET.fromstring(self._ok(self.request("GET", params=params), "ListObjectVersions").body)  # noqa: S314
            for el in root:
                if _local(el.tag) != "Version":
                    continue
                fields = {_local(c.tag): c.text or "" for c in el}
                out.append(
                    S3Version(
                        fields.get("Key", ""),
                        fields.get("VersionId", "null"),
                        fields.get("IsLatest") == "true",
                        int(fields.get("Size") or 0),
                    )
                )
            values = {_local(el.tag): el.text or "" for el in root}
            if values.get("IsTruncated") != "true":
                return out
            markers = {
                "key-marker": values.get("NextKeyMarker", ""),
                "version-id-marker": values.get("NextVersionIdMarker", ""),
            }
            if not markers["key-marker"]:
                raise StepError("ListObjectVersions truncado sin NextKeyMarker")

    def get(self, key: str, version_id: str | None = None) -> S3Reply:
        params = {"versionId": version_id} if version_id else {}
        return self._ok(self.request("GET", key, params), f"GET {key}")

    def put(self, key: str, body: bytes) -> str:
        """Escribe `key` y devuelve su `VersionId`."""
        reply = self._ok(self.request("PUT", key, body=body), f"PUT {key}")
        return reply.headers.get("x-amz-version-id", "")

    def delete_version(self, key: str, version_id: str) -> None:
        self._ok(self.request("DELETE", key, {"versionId": version_id}), f"DELETE {key}?versionId")

    def tenants(self) -> set[str]:
        """Los tenants con foto (`tenants/<t>/snap/`): las organizaciones en S3 (contrato §4)."""
        return {t for key in self.list_keys("tenants/") if "/snap/" in key and (t := tenant_of(key))}


# --- dónde guarda el MCP una organización (también para 9.8 y 12.5) -----------------------------------


@dataclass
class Placement:
    """Dónde guarda el MCP una organización, que decide al usarla por primera vez: en el Volume (`orgs/<slug>`) o en S3,
    en su tenant (contrato de la Fase 2, §4)."""

    backend: str  # "volume" o "s3"
    tenant: str = ""
    logs: int = 0  # entradas del diario del tenant justo antes de la baja (9.4), para ver que la baja se anota (9.8)


def locate(slug: str, volume_dirs: Sequence[str], before: set[str] | None, after: set[str]) -> Placement:
    """En el Volume si `orgs/<slug>` existe; si no, en S3 si desde antes de crearla (`before`, los tenants con foto;
    `None` si el MCP no tiene bucket) hay **exactamente un** tenant nuevo (`after`). Cualquier otra cosa es un error:
    sin saber dónde está, no se puede comprobar su baja ni su disco."""
    if slug in volume_dirs:
        return Placement("volume")
    if before is None:
        raise StepError(f"«{slug}» no tiene directorio en el Volume del MCP y el MCP no tiene bucket")
    new = sorted(after - before)
    check(len(new) == 1, f"«{slug}» no está en el Volume y en S3 hay {len(new)} tenant(s) nuevo(s) (se esperaba 1)")
    return Placement("s3", new[0])


def tenant_logs(s3: S3, tenant: str) -> int:
    """Cuántas entradas tiene el diario de un tenant (`tenants/<t>/log/<n>`)."""
    return sum(1 for key in s3.list_keys(f"tenants/{tenant}/log/") if key_kind(key) == "log")


# --- el grupo -------------------------------------------------------------------------------------


@dataclass
class Written:
    """Lo que alm.1 escribe (para releerlo y para que alm.2 lo busque en el bucket)."""

    doc_path: str
    doc_v1: str
    doc_v2: str
    files: dict[str, bytes]  # ruta → bytes, también el documento vigente
    big_path: str
    big: bytes
    tenant: str = ""


class AlmacenGroup(e2e_uso.UsoGroup):
    """Reutiliza de `uso` la creación y la baja de las organizaciones de cada paso y los clientes del MCP."""

    slug_prefix = "alm"

    def __init__(self, e2e: E2EH4) -> None:
        super().__init__(e2e)
        self.mcp_urls: dict[str, str] = {}
        self.s1_org: e2e_uso.UsoOrg | None = None
        self.written: Written | None = None
        a = self.a
        self.s3 = S3(a.s3_url, a.s3_bucket, a.s3_region, a.s3_access_key, a.s3_secret_key, a.timeout)

    def logins(self) -> list[str]:
        return [self.admin, self.org_admin]

    # --- organizaciones (un handshake por persona y ejecución, como en «catalogo») ------------------
    def add_members(self, org: e2e_uso.UsoOrg, members: dict[str, str]) -> None:
        for email, role in members.items():
            res = self.e.admin_post(f"/api/v1/orgs/{org.slug}/members", {"email": email, "governance_role": role})
            check(res.status == 201, f"añadir a {email} ({role}) a «{org.slug}» → {e2e_uso.describe(res)}")
            self.key(email)
            org.bindings[email] = self.binding(email, org.slug)

    def binding(self, email: str, slug: str) -> dict[str, Any]:
        if email not in self.mcp_urls:
            first = self.e.handshake(email, self.a.bypass_org, ai_ip=False)
            self.mcp_urls[email] = str(first["mcp_url"]).replace(f"/org/{self.a.bypass_org}/", "/org/{slug}/")
            check("{slug}" in self.mcp_urls[email], f"la URL del MCP no lleva /org/<slug>/: {first['mcp_url']}")
        return {"slug": slug, "org": slug, "mcp_url": self.mcp_urls[email].replace("{slug}", slug)}

    def admin_org(self, label: str) -> contextlib.AbstractContextManager[e2e_uso.UsoOrg]:
        return self.org(label, {self.org_admin: "ORG_ADMIN"}, name=f"E2E almacen {label} {self.nonce}")

    # --- el MCP con el plugin ----------------------------------------------------------------------
    def doc(self, text: str) -> str:
        return f"---\ntitle: Almacen {self.nonce}\ntype: knowledge\nroles: []\n---\n{text}\n"

    def write_doc(self, client: McpClient, path: str, text: str, expected: str | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"path": path, "content": self.doc(text)}
        if expected:
            args["expected_sha256"] = expected
        return self.call(client, "baas_write_document", args)

    def write_bytes(self, client: McpClient, files: dict[str, bytes]) -> dict[str, Any]:
        entries = [{"path": p, "content": base64.b64encode(b).decode(), "encoding": "base64"} for p, b in files.items()]
        return self.call(client, "baas_write_files", {"files": entries})

    def upload(self, client: McpClient, path: str, data: bytes) -> dict[str, Any]:
        """Sube `data` por trozos con el plugin (`transfer.upload`) y la coloca con `baas_write_files` (`upload_id`)."""
        try:
            upload_id = transfer.upload(client, path, data, sha256(data))
        except Exception as exc:
            raise StepError(f"carga por trozos de {path}: {type(exc).__name__}: {exc}") from None
        return self.call(client, "baas_write_files", {"files": [{"path": path, "upload_id": upload_id}]})

    def download(self, client: McpClient, path: str, size: int, digest: str) -> bytes:
        """Baja un fichero entero con el plugin (`transfer.download`, por trozos)."""
        sink = _Sink()
        try:
            got = transfer.download(client, path, sink, size=size, sha256=digest)
        except Exception as exc:
            raise StepError(f"descarga por trozos de {path}: {type(exc).__name__}: {exc}") from None
        check(got == digest, f"{path}: la descarga tiene sha256 {got[:12]}… y el fichero {digest[:12]}…")
        return sink.data()

    def list_all(self, client: McpClient) -> dict[str, tuple[str, int]]:
        """`baas_list_files` entero: ruta → (`sha256`, tamaño)."""
        out: dict[str, tuple[str, int]] = {}
        cursor = None
        for _ in range(100):
            args: dict[str, Any] = {"limit": 1000} | ({"cursor": cursor} if cursor else {})
            page = self.call(client, "baas_list_files", args)
            out |= {str(f["path"]): (str(f["sha256"]), int(f["size"])) for f in page.get("files") or []}
            cursor = page.get("next_cursor")
            if not cursor:
                return out
        raise StepError("baas_list_files no termina (100 páginas)")

    def search_paths(self, client: McpClient, query: str) -> list[str]:
        found = self.call(client, "baas_search_knowledge", {"query": query, "limit": 20})
        return [str(r.get("path")) for r in found.get("results") or [] if isinstance(r, dict)]

    def mcp_at(self, url: str, who: str) -> McpClient:
        return McpClient(url, self.key(who), timeout=self.a.timeout)

    # --- alm.1 escribir, leer, buscar, subir por trozos y leer por rangos ---------------------------
    def roundtrip(self) -> str:
        n = self.nonce
        area = f"knowledge/almacen-{n}"
        skill = f"almacen-{n}"
        w = Written(
            doc_path=f"{area}/expediente-reservado-{n}.md",
            doc_v1=(
                f"Primera versión del expediente reservado {n}: la señora Begoña Ñúñez Ibáñez pidió cita el día "
                f"doce para revisar la herencia. Palabra clave zafiro{n}."
            ),
            doc_v2=(
                f"Segunda versión del expediente reservado {n}: la cita de Begoña se movió al catorce por la "
                f"tarde y el notario confirmó la escritura. Palabra clave esmeralda{n}."
            ),
            files={},
            big_path=f"{area}/grande-{n}.bin",
            big=b"",
        )
        w.files = {
            f"skills/{skill}/SKILL.md": (
                f"---\ntitle: Almacen {n}\ntype: skill\nroles: []\nstatus: active\ndescription: Prueba {n}.\n---\n"
                f"# Almacen\nInstrucciones privadas de la skill almacen {n}: calcular el saldo de la cuenta "
                f"cobalto{n}.\n"
            ).encode(),
            f"skills/{skill}/scripts/calcular_{n}.py": f"print('turquesa{n}: saldo reservado')\n".encode(),
            f"{area}/adjunto-{n}.bin": b"\x00\xff\xfe" + f"BINARIO-ALMACEN-{n}".encode() + bytes(range(256)) * 4,
        }
        big = bytearray(secrets.token_bytes(BIG_SIZE))  # aleatorio: no se comprime y se lee por rangos
        marker = f"GRANDE-ALMACEN-{n}".encode()
        for k in range(10):
            big[k * MIB + 777 : k * MIB + 777 + len(marker)] = marker
        w.big = bytes(big)
        before = self.s3.tenants()
        org = self.create_org("s3", {self.org_admin: "ORG_ADMIN"}, name=f"E2E almacen s3 {n}")
        self.s1_org = org
        try:
            notes = self._roundtrip(org, w)
            after = self.s3.tenants()
            new = after - before
            check(len(new) == 1, f"tenants nuevos en el bucket: {len(new)} (se esperaba 1: ¿el MCP no usa S3?)")
            w.tenant = new.pop()
            keys = self.s3.list_keys(f"tenants/{w.tenant}/")
            kinds = [key_kind(k) for k in keys]
            check(f"tenants/{w.tenant}/{SNAP0}" in keys, f"el tenant {w.tenant[:8]}… no tiene {SNAP0}")
            check(kinds.count("dek") == 1, f"claves de datos del tenant: {kinds.count('dek')} (se esperaba 1)")
            check(kinds.count("log") >= 4, f"entradas del diario: {kinds.count('log')} (se esperaban ≥ 4 lotes)")
            check(kinds.count("obj") >= 5, f"objetos de contenido: {kinds.count('obj')} (se esperaban ≥ 5)")
            if self.e.inspector is not None:
                dirs = self.inspector().mcp_org_dirs()
                check(org.slug not in dirs, f"«{org.slug}» tiene directorio en el Volume (debía ir solo a S3)")
            self.written = w
        except BaseException:
            self.s1_org = None
            with contextlib.suppress(Exception):
                self.drop_org(org.slug)
            raise
        return (
            f"«{org.slug}» en S3: tenant {w.tenant[:8]}… con {SNAP0}, {kinds.count('log')} entradas del diario, "
            f"{kinds.count('obj')} objetos y 1 clave de datos; nada en el Volume\n" + notes
        )

    def _roundtrip(self, org: e2e_uso.UsoOrg, w: Written) -> str:
        n = self.nonce
        with self.mcp(org, self.org_admin) as client:
            v1 = self.write_doc(client, w.doc_path, w.doc_v1)
            v2 = self.write_doc(client, w.doc_path, w.doc_v2, expected=str(v1.get("sha256") or ""))
            check(v2.get("version_path"), f"la segunda escritura de {w.doc_path} no guardó la anterior: {v2}")
            self.write_bytes(client, w.files)
            w.files[w.doc_path] = self.doc(w.doc_v2).encode()
            self.upload(client, w.big_path, w.big)
            # leer: cada fichero con su contenido y su sha256
            listing = self.list_all(client)
            for path, data in {**w.files, w.big_path: w.big}.items():
                check(
                    listing.get(path) == (sha256(data), len(data)),
                    f"{path}: baas_list_files da {listing.get(path)} (se esperaba {sha256(data)[:12]}…, {len(data)})",
                )
            for path, data in w.files.items():
                got = self.call(client, "baas_read_document", {"path": path})
                raw = base64.b64decode(got["content"]) if got.get("encoding") == "base64" else got["content"].encode()
                check(
                    raw == data and got.get("sha256") == sha256(data),
                    f"{path}: baas_read_document no devuelve lo escrito",
                )
            # buscar: la versión vigente sí, la anterior no; también el texto de una skill
            check(w.doc_path in self.search_paths(client, f"esmeralda{n}"), f"la búsqueda no encuentra {w.doc_path}")
            check(
                w.doc_path not in self.search_paths(client, f"zafiro{n}"),
                f"la búsqueda encuentra {w.doc_path} por el texto de la versión anterior",
            )
            check(
                f"skills/almacen-{n}/SKILL.md" in self.search_paths(client, f"cobalto{n}"),
                "la búsqueda no encuentra el SKILL.md por su texto",
            )
            # por trozos: entero y por rangos
            whole = self.download(client, w.big_path, len(w.big), sha256(w.big))
            check(whole == w.big, f"{w.big_path}: la descarga por trozos no es lo subido")
            ranges = []
            for offset, length in RANGES:
                got = self.call(
                    client,
                    "baas_read_chunk",
                    {"path": w.big_path, "offset": offset, "length": length, "expected_sha256": sha256(w.big)},
                )
                data = base64.b64decode(got["content"])
                want = w.big[offset : offset + length]
                eof = offset + length >= len(w.big)
                check(
                    data == want and bool(got.get("eof")) == eof and got.get("size") == len(w.big),
                    f"baas_read_chunk({offset}, {length}): {len(data)} B, eof {got.get('eof')} "
                    f"(se esperaban {len(want)} B, eof {eof})",
                )
                ranges.append(f"{offset}+{len(data)}")
        return (
            f"escritos y leídos con su sha256: el documento (2 versiones), SKILL.md, un script y un binario; búsqueda "
            f"de la versión vigente (y no de la anterior) y de la skill\n"
            f"carga por trozos de {len(w.big) / MIB:.1f} MiB con el plugin (transfer.upload) y descarga por trozos "
            f"idéntica; lecturas por rangos {', '.join(ranges)} idénticas"
        )

    # --- alm.2 nada en claro en el bucket --------------------------------------------------------------
    def needles(self, w: Written) -> dict[str, bytes]:
        n = self.nonce
        out: dict[str, bytes] = {}
        out |= text_needles("documento v1", w.doc_v1)
        out |= text_needles("documento v2", w.doc_v2)
        for path, data in w.files.items():
            if path != w.doc_path and not data.startswith(b"\x00"):
                out |= text_needles(f"texto de {path.rsplit('/', 1)[-1]}", data.decode().strip())
        for path in [*w.files, w.big_path]:
            out |= path_needles(path, n)
        for word in (f"zafiro{n}", f"esmeralda{n}", f"cobalto{n}", f"turquesa{n}", f"BINARIO-ALMACEN-{n}"):
            out[f"centinela {word}"] = word.encode()
        out[f"centinela GRANDE-ALMACEN-{n}"] = f"GRANDE-ALMACEN-{n}".encode()
        out["bytes del fichero grande"] = w.big[5 * MIB + 4096 : 5 * MIB + 4096 + 32]
        return out

    def no_plaintext(self) -> str:
        w, org = self.written, self.s1_org
        assert w is not None  # alm.2 depende de alm.1
        assert org is not None
        try:
            return self._no_plaintext(w)
        finally:
            self.s1_org = None
            self.drop_org(org.slug)

    def _no_plaintext(self, w: Written) -> str:
        status = self.s3.versioning()
        check(
            status == "Enabled",
            f"el versionado del bucket está «{status or 'sin activar'}», no Enabled: el contrato lo exige y sin él "
            "alm.2 solo vería las versiones vigentes",
        )
        needles = self.needles(w)
        # control en memoria: el buscador ve el texto entero, un fragmento suelto y una ruta; nada en bytes aleatorios
        text = w.doc_v2.encode()
        probes = {
            "texto entero": b"xx" + text + b"yy",
            "un fragmento": b"\x00" * 7 + text[29 : 29 + WINDOW + STRIDE - 1] + b"\x01",
            "la ruta en JSON": json.dumps({"path": w.doc_path}).encode(),
            "el texto en base64": base64.b64encode(b"Q" + text),
        }
        missed = [name for name, probe in probes.items() if not find_needles(probe, needles)]
        check(not missed, f"control en memoria: el buscador no ve {', '.join(missed)}")
        noise = find_needles(secrets.token_bytes(4 * MIB), needles)
        check(not noise, f"control en memoria: el buscador ve {noise} en bytes aleatorios")
        versioned = self.s3.versioning() == "Enabled"
        # control en el bucket: un objeto en claro cuya versión vigente ya no lleva nada (solo la anterior)
        # sin nada de la ejecución en el nombre: las coincidencias tienen que salir del contenido de cada versión
        control = f"{CONTROL_PREFIX}{secrets.token_hex(16)}"
        plain = f"{w.doc_path}\n{w.doc_v2}\n".encode()
        ids = [self.s3.put(control, plain)]
        if versioned:
            ids.append(self.s3.put(control, b"sustituido sin datos\n"))
        try:
            report = self.scan(needles, versioned)
        finally:
            self.drop_control(control, ids, versioned)
        hits, problems, stats = report
        control_hits = [h for h in hits if h[0] == control]
        other = [h for h in hits if not h[0].startswith(CONTROL_PREFIX)]
        target = (control, ids[0])
        check(
            any((k, v) == target for k, v, _ in control_hits),
            f"control: el escaneo no encuentra el texto en {control} "
            f"(versión {'no vigente' if versioned else 'única'})",
        )
        if versioned:
            check(not any(v == ids[1] for _, v, _ in control_hits), "control: encuentra el texto en la versión vigente")
        lines = [f"{k} ({v[:8]}…): {', '.join(labels[:6])}" for k, v, labels in other[:10]]
        check(not other, f"{len(other)} objeto(s) con datos en claro de alm.1:\n" + "\n".join(lines))
        check(not problems, f"{len(problems)} objeto(s) sin la forma del contrato:\n" + "\n".join(problems[:10]))
        big = [
            h for h in stats["headers"] if h[0].startswith(f"tenants/{w.tenant}/obj/") and h[1].plain_size == len(w.big)
        ]
        check(
            any(h[1].flags == 0 for h in big),
            f"no hay en el tenant de alm.1 un objeto de {len(w.big)} B en claro sin comprimir (el fichero grande)",
        )
        return (
            f"{stats['versions']} versiones de {stats['keys']} objetos ({stats['bytes'] / MIB:.1f} MiB, "
            f"{stats['tenants']} tenants, versionado {'activo' if versioned else 'inactivo'}) sin ninguno de los "
            f"{len(needles)} textos, rutas, centinelas y fragmentos de alm.1; todos con la forma cifrada del contrato "
            f"(claves BAASK de {KEY_BLOB_LEN} B y objetos BAAS v1 con trozos de 64 KiB); el fichero grande, un objeto "
            f"sin comprimir de {encrypted_size(len(w.big))} B\n"
            f"control: el buscador ve el texto entero, un fragmento, la ruta en JSON y el base64 en memoria, nada en "
            f"4 MiB aleatorios, y en el bucket encuentra el objeto en claro de {CONTROL_PREFIX} en su versión "
            f"{'no vigente' if versioned else 'única'} (después borrado)"
        )

    def drop_control(self, control: str, ids: list[str], versioned: bool) -> None:
        """Borra el objeto de control con todas sus versiones (con versionado, un DELETE sin versión solo pondría una
        marca de borrado y el texto seguiría en el bucket)."""
        if not versioned:
            self.s3.request("DELETE", control)
            return
        for version_id in reversed([i for i in ids if i]):
            with contextlib.suppress(StepError):
                self.s3.delete_version(control, version_id)
        leftover = [v for v in self.s3.list_versions(control) if v.key == control]
        check(not leftover, f"no se pudo borrar el objeto de control {control} ({len(leftover)} versiones)")

    def scan(
        self, needles: dict[str, bytes], versioned: bool
    ) -> tuple[list[tuple[str, str, list[str]]], list[str], dict[str, Any]]:
        """Recorre el bucket entero (con todas las versiones si hay versionado): coincidencias por objeto, problemas de
        forma y cifras."""
        versions = self.s3.list_versions() if versioned else [S3Version(k, "", True, 0) for k in self.s3.list_keys()]
        hits: list[tuple[str, str, list[str]]] = []
        problems: list[str] = []
        stats: dict[str, Any] = {
            "versions": len(versions),
            "keys": len({v.key for v in versions}),
            "bytes": 0,
            "tenants": len({t for v in versions if (t := tenant_of(v.key))}),
            "headers": [],
        }
        for v in versions:
            reply = self.s3.get(v.key, v.version_id or None)
            data = reply.body
            stats["bytes"] += len(data)
            meta = " ".join(f"{k}={val}" for k, val in reply.headers.items() if k.startswith("x-amz-meta-"))
            found = find_needles(data, needles) + find_needles(v.key.encode() + b"\n" + meta.encode(), needles)
            if found:
                hits.append((v.key, v.version_id, found))
            if v.key.startswith(CONTROL_PREFIX):
                continue
            problems += [f"{p} (versión {v.version_id[:8]}…)" for p in object_problems(v.key, data)]
            if key_kind(v.key) == "obj" and (header := parse_header(data)) is not None:
                stats["headers"].append((v.key, header))
        return hits, problems, stats

    # --- alm.3 migrar una organización del Volume -----------------------------------------------------
    def migrate(self) -> str:
        insp = self.inspector()
        n = self.nonce
        env = insp.mcp_env()
        check(env.get("BAAS_S3_BUCKET"), "el MCP de la pila no tiene BAAS_S3_BUCKET: no hay a dónde migrar")
        slug = f"{self.slug_prefix}-{n}-vol"
        check(slug not in insp.mcp_org_dirs(), f"«{slug}» ya está en el Volume")
        tenants0 = self.s3.tenants()
        insp.mcp_seed_volume(slug, SEED_SOURCE)
        created = False
        try:
            with self.admin_org("vol") as org:
                created = True
                check(org.slug == slug, f"la organización se llama «{org.slug}», no «{slug}»")
                return self._migrate(insp, org, tenants0)
        finally:
            # Sin organización en la webapp, la siembra quedaría huérfana en el Volume; con ella, su baja la lleva a la
            # cuarentena del MCP (como cualquier otra organización eliminada).
            if not created:
                with contextlib.suppress(Exception):
                    insp.mcp_volume_remove(slug)
            # Si falló entre `migrate` y `--cleanup`, `orgs/.migrated/<slug>` (solo el de esta prueba) quedaría en el
            # Volume; que esté ahí significa que la organización ya está en S3.
            with contextlib.suppress(Exception):
                if slug in insp.mcp_migrated_dirs():
                    insp.mcp_migrate("--cleanup", slug)

    def _migrate(self, insp: Any, org: e2e_uso.UsoOrg, tenants0: set[str]) -> str:
        n, slug = self.nonce, org.slug
        doc_path = f"knowledge/almacen-{n}/historia-{n}.md"
        big_path = f"knowledge/almacen-{n}/volumen-{n}.bin"
        big = secrets.token_bytes(MIGRATE_UPLOAD_SIZE)
        pending = secrets.token_bytes(300_000)
        with self.mcp(org, self.org_admin) as client:
            seeded = self.list_all(client)
            check(seeded, f"la organización sembrada en el Volume no tiene ficheros para el MCP ({SEED_SOURCE})")
            v1 = self.write_doc(client, doc_path, f"Historia {n}, primera versión.")
            self.write_doc(client, doc_path, f"Historia {n}, segunda versión.", expected=str(v1.get("sha256") or ""))
            self.upload(client, big_path, big)
            # una carga a medias en el momento del cambio: se pierde (el cliente recibe upload.unknown)
            begun = self.call(
                client,
                "baas_begin_upload",
                {"path": f"knowledge/almacen-{n}/a-medias-{n}.bin", "size": len(pending), "sha256": sha256(pending)},
            )
            upload_id = str(begun["upload_id"])
            self.call(
                client,
                "baas_put_chunk",
                {"upload_id": upload_id, "offset": 0, "content": base64.b64encode(pending).decode()},
            )
            before = self.list_all(client)
        disk = insp.mcp_volume_sha256(slug)
        content = {p: s for p, s in disk.items() if p.startswith(("knowledge/", "skills/"))}
        check(
            doc_path in content and big_path in content,
            f"lo escrito no está en el Volume (orgs/{slug}): {sorted(content)}",
        )
        bad = [p for p, (s, _) in before.items() if content.get(p) != s]
        check(not bad, f"el MCP y el Volume no coinciden antes de migrar: {bad[:5]}")
        versions = [p for p in disk if p.startswith(".versions/") and not p.endswith(".json")]
        check(versions, "el Volume no guarda ninguna versión anterior (se escribió el documento dos veces)")
        check(self.s3.tenants() == tenants0, "apareció un tenant en S3 antes de migrar (la organización iba al Volume)")
        # migrar con el MCP en marcha (otro proceso en su contenedor)
        rc, out, err = insp.mcp_migrate("--org", slug)
        report = _json_line(out)
        check(
            rc == 0 and report.get("status") == "migrated",
            f"migrate --org {slug} → {rc}: {out.strip()[:300]} {err.strip()[-300:]}",
        )
        check(
            report.get("files") == len(content) and int(report.get("versions") or 0) >= len(versions),
            f"migrate cuenta {report.get('files')} ficheros y {report.get('versions')} versiones "
            f"(el Volume tiene {len(content)} y {len(versions)})",
        )
        rc, out, err = insp.mcp_migrate("--verify", slug)
        verify = _json_line(out)
        check(
            rc == 0 and verify.get("differences") == [],
            f"migrate --verify {slug} → {rc}: {out.strip()[:300]} {err.strip()[-300:]}",
        )
        check(
            slug not in insp.mcp_org_dirs() and slug in insp.mcp_migrated_dirs(),
            f"tras migrar, orgs/{slug} debía pasar a orgs/.migrated/{slug}",
        )
        new = self.s3.tenants() - tenants0
        check(len(new) == 1, f"tenants nuevos en S3 tras migrar: {len(new)} (se esperaba 1)")
        tenant = new.pop()
        logs0 = sum(1 for k in self.s3.list_keys(f"tenants/{tenant}/") if key_kind(k) == "log")
        # el MCP en marcha la sirve desde S3 sin reiniciar: los mismos ficheros con el mismo sha256, leídos enteros
        with self.mcp(org, self.org_admin) as client:
            after = self.list_all(client)
            check(
                after == before,
                f"baas_list_files cambia al migrar: {sorted(set(after.items()) ^ set(before.items()))[:5]}",
            )
            for path, digest in content.items():
                size = before[path][1] if path in before else self._size_of(client, path)
                self.download(client, path, size, digest)
            lost = self._failure_of(client, upload_id, f"knowledge/almacen-{n}/a-medias-{n}.bin")
            check(lost == ["upload.unknown"], f"colocar la carga a medias da {lost} (se esperaba upload.unknown)")
            # escribir después: una versión nueva y otra carga por trozos (la que se perdió, de nuevo)
            v3 = self.write_doc(
                client, doc_path, f"Historia {n}, tercera versión, ya en S3.", expected=before[doc_path][0]
            )
            self.upload(client, f"knowledge/almacen-{n}/a-medias-{n}.bin", pending)
            final = self.list_all(client)
            check(
                final.get(doc_path, ("", 0))[0] == v3.get("sha256"), f"{doc_path}: no se lee la versión escrita en S3"
            )
            self.download(client, f"knowledge/almacen-{n}/a-medias-{n}.bin", len(pending), sha256(pending))
        logs = sum(1 for k in self.s3.list_keys(f"tenants/{tenant}/") if key_kind(k) == "log")
        check(logs >= logs0 + 2, f"el diario del tenant pasó de {logs0} a {logs} entradas (se esperaban 2 más)")
        check(slug not in insp.mcp_org_dirs(), f"escribir tras migrar volvió a crear orgs/{slug} en el Volume")
        rc, out, err = insp.mcp_migrate("--cleanup", slug)
        check(rc == 0, f"migrate --cleanup {slug} → {rc}: {out.strip()[:200]} {err.strip()[-200:]}")
        check(slug not in insp.mcp_migrated_dirs(), f"--cleanup no retiró orgs/.migrated/{slug}")
        return (
            f"«{slug}» sembrada en el Volume (dev-data/orgs/{SEED_SOURCE}: {len(seeded)} ficheros) más un documento en "
            f"dos versiones, {MIGRATE_UPLOAD_SIZE / MIB:.1f} MiB por trozos y una carga a medias; migrate --org: "
            f"{report.get('files')} ficheros, {report.get('versions')} versiones, {report.get('objects')} objetos, "
            f"cambio en {report.get('cutover_seconds')} s; --verify sin diferencias\n"
            f"tras migrar, el MCP en marcha (sin reiniciar) la sirve desde S3 (tenant {tenant[:8]}…): los "
            f"{len(content)} ficheros del Volume se leen enteros con el mismo sha256; la carga a medias recibe "
            f"upload.unknown y, repetida, entra; una tercera versión del documento se escribe en S3 (diario "
            f"{logs0} → {logs}) sin volver a crear orgs/{slug}; --cleanup retira orgs/.migrated/{slug}"
        )

    def _size_of(self, client: McpClient, path: str) -> int:
        got = self.call(client, "baas_read_chunk", {"path": path, "offset": 0, "length": 1})
        return int(got.get("size") or 0)

    def _failure_of(self, client: McpClient, upload_id: str, path: str) -> list[str]:
        """Los códigos con los que `baas_write_files` rechaza colocar `upload_id` en `path` (`[]` si lo coloca)."""
        try:
            client.call_tool("baas_write_files", {"files": [{"path": path, "upload_id": upload_id}]})
        except McpToolError as exc:
            return failure_codes(exc) or [exc.code]
        return []

    # --- alm.4 STORAGE_FULL en un MCP aparte con poco disco local ----------------------------------------
    def storage_full(self) -> str:
        insp = self.inspector()
        n = self.nonce
        path = f"knowledge/almacen-{n}/lleno-{n}.bin"
        zeros = hashlib.sha256()
        for _ in range(TOO_BIG // MIB):
            zeros.update(bytes(MIB))
        digest = zeros.hexdigest()
        with self.admin_org("cap") as org, tempfile.TemporaryDirectory(prefix="baas-e2e-alm-") as tmp:
            sparse = Path(tmp) / "grande.bin"
            with sparse.open("wb") as fh:
                fh.truncate(TOO_BIG)  # disperso: no ocupa disco y nunca se llega a leer
            with self.mcp(org, self.org_admin) as client:
                self.write_doc(client, f"knowledge/almacen-{n}/nota-{n}.md", f"Nota {n} del disco lleno.")
                begun = self.call(client, "baas_begin_upload", {"path": path, "size": TOO_BIG, "sha256": digest})
                self.call(client, "baas_abort_upload", {"upload_id": begun["upload_id"]})
            url = insp.capacity_mcp_start(n, CAPACITY, self.a.usage_timeout)
            try:
                with self.mcp_at(f"{url}/org/{org.slug}/mcp", self.org_admin) as client:
                    listed = self.list_all(client)
                    check(
                        f"knowledge/almacen-{n}/nota-{n}.md" in listed,
                        f"el MCP aparte no ve la nota de «{org.slug}» en S3: {sorted(listed)[:5]}",
                    )
                    small = self.call(client, "baas_begin_upload", {"path": path, "size": FITS})
                    self.call(client, "baas_abort_upload", {"upload_id": small["upload_id"]})
                    error = _upload_error(client, path, sparse, digest, TOO_BIG)
                uploads = insp.capacity_mcp_uploads()
            finally:
                insp.capacity_mcp_stop()
        check(error is not None, f"una carga de {TOO_BIG // MIB} MiB con {CAPACITY // MIB} MiB de disco local entró")
        assert error is not None
        check(
            error.code == "STORAGE_FULL",
            f"la carga grande recibe {error.code}: {error.message} (se esperaba STORAGE_FULL)",
        )
        check(
            error.payload.get("message") == STORAGE_FULL_ES,
            f"el mensaje de STORAGE_FULL no es el del contrato §6: {error.payload.get('message')!r}",
        )
        shown = error.render()
        check(shown == f"[BAAS_MCP_STORAGE_FULL] STORAGE_FULL: {STORAGE_FULL_ES}", f"el plugin muestra {shown!r}")
        check(not uploads, f"el rechazo dejó cargas en el disco local del MCP aparte: {uploads}")
        return (
            f"MCP aparte (otro contenedor, misma imagen, red, entorno y clave; /data propio y disco local dentro; "
            f"BAAS_LOCAL_CAPACITY_BYTES={CAPACITY}) sirviendo «{org.slug}» desde S3: una carga de {FITS // MIB} MiB "
            f"empieza y la de {TOO_BIG // MIB} MiB (transfer.upload del plugin) recibe STORAGE_FULL sin dejar ninguna "
            f"carga en su disco local; el plugin muestra:\n{shown}\n"
            f"control: el MCP de la pila (disco sin acotar) empieza la misma carga de {TOO_BIG // MIB} MiB"
        )

    # --- alm.5 sin la clave maestra no arranca; con ella vuelve con todo -----------------------------------
    def master_key(self) -> str:
        insp = self.inspector()
        n = self.nonce
        doc_path = f"knowledge/almacen-{n}/clave-{n}.md"
        big_path = f"knowledge/almacen-{n}/clave-{n}.bin"
        big = secrets.token_bytes(2 * MIB + 5)
        notes: list[str] = []
        with self.admin_org("key") as org:
            with self.mcp(org, self.org_admin) as client:
                self.write_doc(client, doc_path, f"Lo escrito antes de quitar la clave {n}.")
                self.upload(client, big_path, big)
                written = self.list_all(client)
            insp.mcp_key_check()  # keys-init existe y tiene la clave del host: se podrá restaurar
            snapshot = self.bucket_snapshot()
            failed = False
            try:
                for case, value in (("sin el fichero de la clave", None), ("con otra clave", _random_key())):
                    since = _now_rfc3339()
                    insp.mcp_key_set(value)
                    insp.service_control("mcp-server", "stop")
                    insp.service_control("mcp-server", "start")
                    notes.append(self._refuses(insp, org, case, snapshot, since, value))
            except BaseException:
                failed = True
                raise
            finally:
                self._restore_key(insp, org, failed)
            with self.mcp(org, self.org_admin) as client:
                again = self.list_all(client)
                check(again == written, f"tras volver con la clave, baas_list_files cambia: {again} ≠ {written}")
                self.download(client, big_path, len(big), sha256(big))
                self.write_doc(
                    client, doc_path, f"Escrito después de restaurar la clave {n}.", expected=written[doc_path][0]
                )
        return "\n".join(
            [
                *notes,
                "con la clave (keys-init de la pila otra vez): el MCP vuelve, lo escrito antes se lee igual "
                f"(el documento y {len(big) / MIB:.1f} MiB por trozos) y se puede escribir",
            ]
        )

    def bucket_snapshot(self) -> set[tuple[str, str]]:
        if self.s3.versioning() == "Enabled":
            return {(v.key, v.version_id) for v in self.s3.list_versions()}
        return {(k, "") for k in self.s3.list_keys()}

    def _refuses(
        self, insp: Any, org: e2e_uso.UsoOrg, case: str, snapshot: set[tuple[str, str]], since: str, key: str | None
    ) -> str:
        """El MCP arrancó y no atiende: `/healthz` 503 (estable), el plugin recibe `UNAVAILABLE` y no hay objetos
        nuevos en el bucket; el log dice por qué y no lleva la clave."""
        deadline = time.monotonic() + self.a.usage_timeout
        status, body = 0, ""
        while time.monotonic() < deadline:
            status, body = insp.mcp_healthz()
            if status:
                break
            time.sleep(1)
        if key is None:
            check(
                not insp.mcp_key_present(),
                f"{case}: el contenedor del MCP tiene la clave (¿el motor volvió a ejecutar keys-init al arrancarlo?)",
            )
        check(status == 503, f"{case}: /healthz del MCP → {status or 'sin respuesta'} {body[:120]} (se esperaba 503)")
        try:
            with self.mcp(org, self.org_admin) as client:
                client.call_tool("baas_list_files", {})
            raise StepError(f"{case}: el MCP atendió baas_list_files")
        except McpToolError as exc:
            check(
                exc.code == "UNAVAILABLE",
                f"{case}: el plugin recibe {exc.code}: {exc.message} (se esperaba UNAVAILABLE)",
            )
        time.sleep(NO_KEY_SETTLE)
        status, body = insp.mcp_healthz()
        check(status == 503, f"{case}: /healthz pasó a {status} {body[:120]} sin la clave buena")
        created = sorted(self.bucket_snapshot() - snapshot)
        check(not created, f"{case}: el MCP creó {len(created)} objeto(s) en el bucket: {created[:5]}")
        # El log: con journald (podman sin root) puede faltar lo de un arranque posterior al primero; si está, tiene que
        # decir por qué no atiende y no puede llevar la clave
        logs = insp.service_logs("mcp-server", since)
        if key is not None:
            check(key not in logs and key.rstrip("=") not in logs, f"{case}: el log del MCP lleva la clave")
        why = next((line for line in logs.splitlines() if "no arranca" in line), "")
        said = f"; log: {_log_reason(why)}" if why else " (el motor no devolvió el log de este arranque)"
        return (
            f"{case}: el MCP reiniciado responde /healthz 503, el plugin recibe UNAVAILABLE y no crea ningún objeto"
            + said
        )

    def _restore_key(self, insp: Any, org: e2e_uso.UsoOrg, failed: bool) -> None:
        """Siempre: keys-init vuelve a copiar la clave del host al volumen y el MCP arranca con ella."""
        errors = []
        try:
            insp.mcp_key_restore()
        except Exception as exc:
            errors.append(f"keys-init: {exc}")
        for action in ("stop", "start"):
            try:
                insp.service_control("mcp-server", action)
            except Exception as exc:
                errors.append(f"{action} del MCP: {exc}")
        try:
            self.wait_mcp(org)
        except Exception as exc:
            errors.append(f"el MCP no vuelve: {exc}")
        if errors:
            hint = (
                "restaura la pila con scripts/dev-up.sh --no-build --fake-upstream (keys-init copia la clave de "
                "BAAS_DEV_KEYS_DIR)"
            )
            if not failed:
                raise StepError("no se pudo restaurar la clave del MCP: " + "; ".join(errors) + f"\n{hint}")
            print(f"          (no se pudo restaurar la clave del MCP: {'; '.join(errors)}; {hint})")

    # --- el recorrido ---------------------------------------------------------------------------------
    def register(self, runner: Runner, base: list[str]) -> None:
        step = runner.step
        s1 = "alm.1 escribir, leer, buscar, subir por trozos y leer por rangos contra el MCP sobre S3"
        step(s1, self.roundtrip, needs=base)
        step(
            "alm.2 ningún objeto del bucket (con sus versiones) contiene el texto ni las rutas de alm.1",
            self.no_plaintext,
            needs=[s1],
        )
        if self.e.inspector is not None:
            step(
                "alm.3 migrar una organización sembrada en el Volume: mismo sha256, --verify vacío y servida desde S3",
                self.migrate,
                needs=base,
            )
            step(
                "alm.4 un MCP aparte con poco disco local: la carga grande recibe STORAGE_FULL y el plugin lo muestra",
                self.storage_full,
                needs=base,
            )
            step(
                "alm.5 sin la clave maestra el MCP no arranca ni crea objetos; con ella vuelve con lo escrito",
                self.master_key,
                needs=base,
            )


class _Sink:
    """Un `BinaryIO` mínimo para `transfer.download` que guarda lo escrito."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data: bytes) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def data(self) -> bytes:
        return b"".join(self._parts)


def _json_line(out: str) -> dict[str, Any]:
    """La última línea JSON de la salida de una orden `baas-mcp migrate`."""
    for line in reversed(out.strip().splitlines()):
        with contextlib.suppress(ValueError):
            data = json.loads(line)
            if isinstance(data, dict):
                return data
    return {}


def _upload_error(client: McpClient, path: str, source: Path, digest: str, size: int) -> McpToolError | None:
    """El error de herramienta con el que el MCP rechaza la carga del plugin (`transfer.upload`); `None` si entra (y
    entonces se descarta)."""
    try:
        upload_id = transfer.upload(client, path, source, digest, size=size)
    except McpToolError as exc:
        return exc
    transfer.abort(client, [upload_id])
    return None


def _log_reason(line: str) -> str:
    """El mensaje y el motivo de una línea de log JSON del MCP (o la línea, recortada)."""
    with contextlib.suppress(ValueError):
        data = json.loads(line)
        if isinstance(data, dict):
            return f"«{data.get('msg')}» ({str(data.get('reason') or '')[:160]})"
    return line[:200]


def _random_key() -> str:
    """Una clave maestra de 32 bytes en base64 (contrato §3) que no es la de la pila."""
    return base64.b64encode(secrets.token_bytes(32)).decode()


def _now_rfc3339() -> str:
    """El instante actual para `logs --since` (como el grupo «uso»)."""
    return e2e_uso.rfc3339(datetime.datetime.now(datetime.timezone.utc))

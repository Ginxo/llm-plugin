"""Grupo «almacen» (alm.1–alm.5) de la prueba de punta a punta de H4 (`dev/e2e_almacen.py` y el inspector de
`dev/e2e_h4.py`).

Los pasos se ejecutan contra la pila real (la simulada de `dev/fake_h4_stack.py` no tiene S3 ni MCP con almacén); aquí
se prueban las utilidades con las que deciden (sobre todo el buscador de alm.2, que no puede dar falsos negativos), el
cliente S3 contra un servidor falso con varias páginas y las órdenes que el inspector manda a los contenedores (con un
motor falso que las anota). Con `unittest` (se ejecutan con `pytest` en la CI).
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import secrets
import stat
import sys
import tempfile
import threading
import unittest
import urllib.parse
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dev"))

import e2e_almacen as alm
import e2e_h4

from baas_plugin.errors import McpToolError

T = "0123456789abcdef0123456789abcdef"


def sealed(plain_size: int, *, flags: int = 0, chunk: int = alm.CHUNK, extra: int = 0) -> bytes:
    """Un objeto con la forma del contrato §2: cabecera de 38 B y un cuerpo aleatorio del tamaño cifrado."""
    header = (
        alm.MAGIC + bytes([1]) + (1).to_bytes(4, "big") + bytes([flags]) + chunk.to_bytes(4, "big")
        + plain_size.to_bytes(8, "big") + secrets.token_bytes(16)
    )  # fmt: skip
    return header + secrets.token_bytes(alm.encrypted_size(plain_size, chunk) - alm.HEADER_LEN + extra)


class KeysAndFormatTest(unittest.TestCase):
    def test_key_kinds_of_the_contract(self) -> None:
        self.assertEqual(alm.key_kind("global/names-1"), "names")
        self.assertEqual(alm.key_kind(f"tenants/{T}/keys/knowledge-2"), "dek")
        self.assertEqual(alm.key_kind(f"tenants/{T}/log/{'1'.zfill(20)}"), "log")
        self.assertEqual(alm.key_kind(f"tenants/{T}/snap/{'0' * 20}"), "snap")
        self.assertEqual(alm.key_kind(f"tenants/{T}/obj/{T}"), "obj")
        bad = ["global/names-0", f"tenants/{T}/obj/knowledge/a.md", f"tenants/{T}/log/42", "tenants/x/obj/y"]
        bad += [f"tenants/{T.upper()}/obj/{T}", "orgs/demo/knowledge/a.md", f"tenants/{T}/snap/{'0' * 20}/x"]
        for key in bad:
            self.assertIsNone(alm.key_kind(key), key)
        self.assertEqual(alm.tenant_of(f"tenants/{T}/obj/{T}"), T)
        self.assertIsNone(alm.tenant_of("global/names-1"))

    def test_encrypted_size_of_the_contract(self) -> None:
        self.assertEqual(alm.encrypted_size(0), 54)  # un cuerpo vacío: un trozo solo con su etiqueta
        self.assertEqual(alm.encrypted_size(alm.CHUNK), 38 + alm.CHUNK + 16)
        self.assertEqual(alm.encrypted_size(alm.CHUNK + 1), 38 + alm.CHUNK + 1 + 32)

    def test_a_well_formed_object_has_no_problems(self) -> None:
        for size in (0, 1, 1000, alm.CHUNK, 3 * alm.CHUNK + 5):
            self.assertEqual(alm.object_problems(f"tenants/{T}/obj/{T}", sealed(size)), [], size)
        self.assertEqual(alm.object_problems(f"tenants/{T}/log/{'1'.zfill(20)}", sealed(500, flags=1)), [])
        blob = alm.KEY_MAGIC + secrets.token_bytes(alm.KEY_BLOB_LEN - 5)
        self.assertEqual(alm.object_problems("global/names-1", blob), [])
        self.assertEqual(alm.object_problems(f"tenants/{T}/keys/knowledge-1", blob), [])

    def test_plaintext_and_broken_objects_are_problems(self) -> None:
        key = f"tenants/{T}/obj/{T}"
        cases = {
            "en claro": "El expediente de Begoña, en claro y sin cabecera.".encode() * 10,
            "tamaño": sealed(1000, extra=1),
            "trozo": sealed(1000, chunk=4096),
            "zstd en claro": sealed(1000)[:38] + alm.ZSTD_MAGIC + secrets.token_bytes(1000 + 16 - 4),
            "entropía": sealed(8000)[:38] + b"a" * (8000 + 16 * 1),
        }
        for name, data in cases.items():
            self.assertNotEqual(alm.object_problems(key, data), [], name)
        self.assertNotEqual(alm.object_problems(f"tenants/{T}/snap/{'0' * 20}", sealed(500)), [], "foto sin zstd")
        self.assertNotEqual(alm.object_problems("global/names-1", b"BAASK" + b"x" * 10), [])
        self.assertNotEqual(alm.object_problems(f"tenants/{T}/knowledge/a.md", sealed(10)), [], "clave con ruta")

    def test_parse_header(self) -> None:
        header = alm.parse_header(sealed(12345, flags=1))
        assert header is not None
        self.assertEqual((header.version, header.dek_version, header.flags, header.chunk_size, header.plain_size),
                         (1, 1, 1, alm.CHUNK, 12345))  # fmt: skip
        self.assertIsNone(alm.parse_header(b"BAAS"))
        self.assertIsNone(alm.parse_header(b"XXXX" + bytes(40)))

    def test_entropy(self) -> None:
        self.assertEqual(alm.entropy(b""), 0.0)
        self.assertEqual(alm.entropy(b"a" * 100), 0.0)
        self.assertGreater(alm.entropy(secrets.token_bytes(1 << 16)), 7.9)
        self.assertLess(alm.entropy(("Texto normal del expediente. " * 200).encode()), 5.0)


class NeedlesTest(unittest.TestCase):
    TEXT = (
        "Primera versión del expediente reservado qwertyuiop: la señora Begoña Ñúñez Ibáñez pidió cita el día doce "
        "para revisar la herencia. Palabra clave zafiroqwertyuiop."
    )

    def test_the_whole_text_and_any_long_enough_fragment_are_found(self) -> None:
        needles = alm.text_needles("doc", self.TEXT)
        self.assertIn("doc", alm.find_needles(b"..." + self.TEXT.encode() + b"...", needles))
        span = alm.WINDOW + alm.STRIDE - 1
        for start in range(len(self.TEXT) - span + 1):
            fragment = self.TEXT[start : start + span].encode()
            self.assertTrue(alm.find_needles(b"\x00" + fragment + b"\xff", needles), f"fragmento en {start}")

    def test_json_escapes_and_base64_at_any_alignment(self) -> None:
        needles = alm.text_needles("doc", self.TEXT)
        self.assertTrue(alm.find_needles(json.dumps({"t": self.TEXT}).encode(), needles))  # ñ…
        for prefix in (b"", b"a", b"ab", b"abc", b"abcd"):
            self.assertTrue(alm.find_needles(base64.b64encode(prefix + self.TEXT.encode() + b"zz"), needles), prefix)

    def test_paths_only_their_own_components(self) -> None:
        nonce = "qwertyuiop"
        needles = alm.path_needles(f"knowledge/almacen-{nonce}/guía de {nonce}.md", nonce)
        values = set(needles.values())
        self.assertIn(f"knowledge/almacen-{nonce}/guía de {nonce}.md".encode(), values)
        self.assertIn(urllib.parse.quote(f"knowledge/almacen-{nonce}/guía de {nonce}.md").encode(), values)
        self.assertIn(f"almacen-{nonce}".encode(), values)
        self.assertIn(f"guía de {nonce}".encode(), values)
        self.assertNotIn(b"knowledge", values)  # aparece en las claves del contrato (`keys/knowledge-1`)

    def test_nothing_is_found_in_random_bytes_or_in_the_contract_keys(self) -> None:
        nonce = "qwertyuiop"
        needles = alm.text_needles("doc", self.TEXT) | alm.path_needles(
            f"knowledge/almacen-{nonce}/a-{nonce}.md", nonce
        )
        self.assertEqual(alm.find_needles(secrets.token_bytes(1 << 20), needles), [])
        self.assertEqual(alm.find_needles(f"tenants/{T}/keys/knowledge-1\nglobal/names-1".encode(), needles), [])

    def test_short_texts_have_no_fragments(self) -> None:
        self.assertEqual(alm._windows("corto"), [])
        self.assertEqual(set(alm.text_needles("x", "corto")), {"x"})


class SmallHelpersTest(unittest.TestCase):
    def test_failure_codes(self) -> None:
        exc = McpToolError("INVALID_ARGUMENT", "x", {"error": "INVALID_ARGUMENT", "failures": [
            {"path": "a", "code": "upload.unknown"}, {"path": "b", "code": "content.invalid"}, "basura"]})  # fmt: skip
        self.assertEqual(alm.failure_codes(exc), ["upload.unknown", "content.invalid"])
        self.assertEqual(alm.failure_codes(McpToolError("UNAVAILABLE", "x")), [])

    def test_json_line_takes_the_last_json_object(self) -> None:
        out = 'aviso suelto\n{"org": "a", "status": "migrated"}\n'
        self.assertEqual(alm._json_line(out), {"org": "a", "status": "migrated"})
        self.assertEqual(alm._json_line("nada"), {})

    def test_random_key_is_32_bytes_in_base64(self) -> None:
        key = alm._random_key()
        self.assertRegex(key, e2e_h4._MASTER_KEY_B64)
        self.assertEqual(len(base64.b64decode(key)), 32)

    def test_log_reason(self) -> None:
        line = json.dumps({"msg": "el almacén S3 no arranca", "reason": "falta la clave"})
        self.assertEqual(alm._log_reason(line), "«el almacén S3 no arranca» (falta la clave)")
        self.assertEqual(alm._log_reason("texto"), "texto")

    def test_storage_full_message_is_the_one_of_the_contract(self) -> None:
        self.assertEqual(
            alm.STORAGE_FULL_ES,
            "El almacenamiento temporal del servidor está lleno; la operación no se ha realizado. Inténtalo de nuevo "
            "más tarde o avisa a tu administrador.",
        )


# --- cliente S3 contra un servidor falso ---------------------------------------------------------


class FakeS3(BaseHTTPRequestHandler):
    """ListObjectVersions y ListObjectsV2 en páginas de `PAGE` (para probar la paginación) y GET con `versionId`."""

    PAGE = 2
    versions: ClassVar[list[tuple[str, str]]] = []
    seen: ClassVar[list[str]] = []

    def log_message(self, *args: object) -> None:
        return

    def do_GET(self) -> None:
        parts = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
        self.seen.append(self.headers.get("Authorization", ""))
        ns = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
        if "versions" in q:
            rows = sorted(self.versions)
            start = 0
            if q.get("key-marker"):
                start = rows.index((q["key-marker"], q["version-id-marker"])) + 1
            page, rest = rows[start : start + self.PAGE], rows[start + self.PAGE :]
            body = "".join(f"<Version><Key>{k}</Key><VersionId>{v}</VersionId><IsLatest>true</IsLatest><Size>1</Size>"
                           "</Version>" for k, v in page)  # fmt: skip
            body += "<DeleteMarker><Key>borrado</Key><VersionId>m</VersionId></DeleteMarker>"
            more = "<IsTruncated>false</IsTruncated>"
            if rest:
                more = (f"<IsTruncated>true</IsTruncated><NextKeyMarker>{page[-1][0]}</NextKeyMarker>"
                        f"<NextVersionIdMarker>{page[-1][1]}</NextVersionIdMarker>")  # fmt: skip
            self._send(200, f"<ListVersionsResult {ns}>{body}{more}</ListVersionsResult>".encode())
        elif q.get("list-type") == "2":
            keys = sorted({k for k, _ in self.versions if k.startswith(q.get("prefix", ""))})
            start = int(q.get("continuation-token") or 0)
            page, rest = keys[start : start + self.PAGE], keys[start + self.PAGE :]
            body = "".join(f"<Contents><Key>{k}</Key></Contents>" for k in page)
            more = (f"<IsTruncated>true</IsTruncated><NextContinuationToken>{start + self.PAGE}</NextContinuationToken>"
                    if rest else "<IsTruncated>false</IsTruncated>")  # fmt: skip
            self._send(200, f"<ListBucketResult {ns}>{body}{more}</ListBucketResult>".encode())
        elif "versioning" in q:
            self._send(
                200, f"<VersioningConfiguration {ns}><Status>Enabled</Status></VersioningConfiguration>".encode()
            )
        else:
            self._send(200, f"{parts.path}?{q.get('versionId')}".encode())

    def _send(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextlib.contextmanager
def fake_s3(versions: list[tuple[str, str]]) -> Iterator[alm.S3]:
    FakeS3.versions = versions
    FakeS3.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeS3)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield alm.S3(f"http://127.0.0.1:{server.server_address[1]}", "cubo", "us-east-1", "id", "secreto", 5)
    finally:
        server.shutdown()
        server.server_close()


class S3ClientTest(unittest.TestCase):
    VERSIONS: ClassVar[list[tuple[str, str]]] = [
        ("global/names-1", "v1"),
        (f"tenants/{T}/obj/{T}", "v1"),
        (f"tenants/{T}/obj/{T}", "v2"),
        (f"tenants/{T}/snap/{'0' * 20}", "v1"),
        (f"tenants/{'f' * 32}/log/{'1'.zfill(20)}", "v1"),
    ]

    def test_every_page_of_versions_is_read_and_delete_markers_are_skipped(self) -> None:
        with fake_s3(self.VERSIONS) as s3:
            got = [(v.key, v.version_id) for v in s3.list_versions()]
            self.assertEqual(got, sorted(self.VERSIONS))
            self.assertTrue(all(a.startswith("AWS4-HMAC-SHA256 Credential=id/") for a in FakeS3.seen))

    def test_every_page_of_keys_and_the_tenants_with_a_snapshot(self) -> None:
        with fake_s3(self.VERSIONS) as s3:
            self.assertEqual(
                s3.list_keys("tenants/"), sorted({k for k, _ in self.VERSIONS if k.startswith("tenants/")})
            )
            self.assertEqual(s3.tenants(), {T})
            self.assertEqual(s3.versioning(), "Enabled")

    def test_get_asks_for_the_version(self) -> None:
        with fake_s3(self.VERSIONS) as s3:
            self.assertEqual(s3.get(f"tenants/{T}/obj/{T}", "v2").body, f"/cubo/tenants/{T}/obj/{T}?v2".encode())

    def test_an_unreachable_s3_is_a_step_error(self) -> None:
        s3 = alm.S3("http://127.0.0.1:9", "cubo", "us-east-1", "id", "secreto", 2)
        with self.assertRaises(e2e_h4.StepError) as ctx:
            s3.list_keys()
        self.assertIn("--s3-url", str(ctx.exception))


# --- el inspector (órdenes a los contenedores) -------------------------------------------------------


class InspectorTest(unittest.TestCase):
    """Los métodos del grupo «almacen» de `ContainerInspector` con un motor falso que anota cada orden (y el valor de
    `BAAS_E2E_KEY` de su entorno) y responde lo dado."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.log = root / "calls.jsonl"
        self.replies = root / "replies.json"
        self.replies.write_text("{}")
        engine = root / "engine"
        engine.write_text(
            f"""#!{sys.executable}
import json, os, sys
argv = sys.argv[1:]
open({str(self.log)!r}, "a").write(json.dumps([argv, os.environ.get("BAAS_E2E_KEY")]) + "\\n")
if argv[0] == "ps":
    print("cid-" + [a for a in argv if a.startswith("label=com.docker.compose.service=")][0].split("=")[-1])
    sys.exit(0)
replies = json.load(open({str(self.replies)!r}))
for needle, (out, err, rc) in replies.items():
    if needle in " ".join(argv):
        sys.stdout.write(out)
        sys.stderr.write(err)
        sys.exit(rc)
"""
        )
        engine.chmod(engine.stat().st_mode | stat.S_IXUSR)
        self.inspector = e2e_h4.ContainerInspector(str(engine), "f2b-e1")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def reply(self, replies: dict[str, tuple[str, str, int]]) -> None:
        self.replies.write_text(json.dumps(replies))

    def runs(self) -> list[tuple[list[str], str | None]]:
        calls = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return [(argv, key) for argv, key in calls if argv[0] != "ps"]

    def test_migrate_runs_in_the_mcp_container_and_returns_code_and_output(self) -> None:
        self.reply({"migrate --verify": ('{"org": "acme", "differences": []}\n', "aviso\n", 1)})
        self.assertEqual(self.inspector.mcp_migrate("--verify", "acme"),
                         (1, '{"org": "acme", "differences": []}\n', "aviso\n"))  # fmt: skip
        self.assertEqual(self.runs()[0][0], ["exec", "cid-mcp-server", "baas-mcp", "migrate", "--verify", "acme"])

    def test_bad_options_slugs_and_sources_are_refused_before_any_command(self) -> None:
        for option, slug in (("--all", "acme"), ("--org", "a b"), ("--cleanup", "../x"), ("--org; rm", "acme")):
            with self.assertRaises(e2e_h4.StepError, msg=option):
                self.inspector.mcp_migrate(option, slug)
        with self.assertRaises(e2e_h4.StepError):
            self.inspector.mcp_seed_volume("acme", "../../etc")
        with self.assertRaises(e2e_h4.StepError):
            self.inspector.mcp_volume_remove("..")
        with self.assertRaises(e2e_h4.StepError):
            self.inspector.capacity_mcp_start("ABC; rm", 1 << 26, 1)
        with self.assertRaises(e2e_h4.StepError):
            self.inspector.capacity_mcp_start("abc", 1 << 40, 1)
        self.assertEqual(self.runs(), [])

    def test_seed_copies_a_dev_data_organization_without_overwriting(self) -> None:
        self.inspector.mcp_seed_volume("acme", "demo")
        argv = self.runs()[0][0]
        self.assertEqual(argv[:4], ["exec", "cid-mcp-server", "sh", "-c"])
        self.assertIn('if [ -e "$d" ]', argv[4])
        self.assertEqual(argv[5:], ["sh", "/data", "acme", e2e_h4.DEV_DATA_DIR, "demo"])

    def test_volume_sha256_is_relative_to_the_organization(self) -> None:
        a, b = "a" * 64, "b" * 64
        self.reply({"sha256sum": (f"{a}  ./knowledge/x.md\n{b}  ./.versions/knowledge/x.md/v1\nbasura\n", "", 0)})
        self.assertEqual(self.inspector.mcp_volume_sha256("acme"),
                         {"knowledge/x.md": a, ".versions/knowledge/x.md/v1": b})  # fmt: skip
        self.assertEqual(self.runs()[0][0][-1], "/data/orgs/acme")

    def test_healthz_says_zero_when_the_mcp_does_not_answer(self) -> None:
        self.reply({"python3": ('{"status": 503, "body": "{}"}\n', "", 0)})
        self.assertEqual(self.inspector.mcp_healthz(), (503, "{}"))
        self.reply({"python3": ("", "Error: container is not running", 125)})
        self.assertEqual(self.inspector.mcp_healthz(), (0, "Error: container is not running"))

    def keys_replies(self, present: str = "si") -> dict[str, tuple[str, str, int]]:
        keys_init = {"Image": "sha256:imagen", "Mounts": [
            {"Type": "bind", "Source": "/home/x/keys/mcp-master.key", "Destination": "/src/mcp-master.key"},
            {"Type": "volume", "Name": "f2b-e1_mcp-keys", "Destination": "/mcp"}]}  # fmt: skip
        mcp = {
            "Image": "sha256:mcp",
            "Mounts": [{"Type": "volume", "Name": "f2b-e1_mcp-keys", "Destination": "/run/secrets"}],
        }
        return {
            "inspect cid-keys-init": (json.dumps([keys_init]), "", 0),
            "inspect cid-mcp-server": (json.dumps([mcp]), "", 0),
            "id -u": ("10001\n", "", 0),
            "id -g": ("10001\n", "", 0),
            "if [ -s": (f"{present}\n", "", 0),
            "wait cid-keys-init": ("0\n", "", 0),
        }

    def test_the_key_is_not_touched_without_knowing_how_to_restore_it(self) -> None:
        with self.assertRaises(e2e_h4.StepError):
            self.inspector.mcp_key_set(None)
        self.assertEqual(self.runs(), [])
        replies = self.keys_replies()
        replies["inspect cid-keys-init"] = (json.dumps([{"Image": "i", "Mounts": []}]), "", 0)
        self.reply(replies)
        with self.assertRaises(e2e_h4.StepError):
            self.inspector.mcp_key_check()
        with self.assertRaises(e2e_h4.StepError):
            self.inspector.mcp_key_set(None)

    def test_remove_and_replace_the_volume_copy_with_the_key_only_in_the_environment(self) -> None:
        self.reply(self.keys_replies())
        self.inspector.mcp_key_check()
        self.inspector.mcp_key_set(None)
        key = alm._random_key()
        self.inspector.mcp_key_set(key)
        with self.assertRaises(e2e_h4.StepError):
            self.inspector.mcp_key_set("no-es-una-clave")
        runs = [(argv, env) for argv, env in self.runs() if argv[0] == "run"]
        self.assertEqual(len(runs), 2)
        (remove, env0), (replace, env1) = runs
        for argv in (remove, replace):
            self.assertEqual(
                argv[:8], ["run", "--rm", "--user", "0", "--network", "none", "-v", "f2b-e1_mcp-keys:/mcp"]
            )
            self.assertIn("sha256:imagen", argv)
            self.assertEqual(argv[-2:], ["/mcp/mcp-master.key", "10001:10001"])
            self.assertNotIn(key, " ".join(argv))  # la clave nunca en la línea de órdenes
        self.assertIsNone(env0)
        self.assertEqual(env1, key)
        self.assertIn("-e", replace)
        self.assertIn("BAAS_E2E_KEY", replace)

    def test_restore_runs_keys_init_and_checks_its_exit_code(self) -> None:
        replies = self.keys_replies()
        self.reply(replies)
        self.inspector.mcp_key_restore()
        self.assertEqual([argv[:2] for argv, _ in self.runs()], [["start", "cid-keys-init"], ["wait", "cid-keys-init"]])
        replies["wait cid-keys-init"] = ("1\n", "", 0)
        self.reply(replies)
        with self.assertRaises(e2e_h4.StepError):
            self.inspector.mcp_key_restore()

    def test_local_index_lists_the_files_of_one_tenant(self) -> None:
        info = {"Config": {"Env": ["BAAS_LOCAL_DIR=/local"]}}
        self.reply({
            "inspect cid-mcp-server": (json.dumps([info]), "", 0),
            "find /local/index": (f"{T}.sqlite\t8192\n{T}.sqlite-wal\t32\nbasura\n", "", 0),
        })  # fmt: skip
        self.assertEqual(self.inspector.mcp_local_index(T), [(f"{T}.sqlite", 8192), (f"{T}.sqlite-wal", 32)])
        find = next(argv for argv, _ in self.runs() if "find" in argv)
        self.assertEqual(find[-4:], ["-name", f"{T}.sqlite*", "-printf", "%f\t%s\n"])
        with self.assertRaises(e2e_h4.StepError):
            self.inspector.mcp_local_index("../x")

    def test_capacity_mcp_copies_image_network_environment_and_key(self) -> None:
        info = {"Image": "sha256:mcp", "Config": {"Env": [
            "PATH=/x", "BAAS_S3_BUCKET=baas-dev-mcp", "AWS_SECRET_ACCESS_KEY=secreto",
            "BAAS_SEED_DIR=/opt/baas/dev-data", "BAAS_LOCAL_CAPACITY_BYTES="]},
            "Mounts": [{"Type": "volume", "Name": "f2b-e1_mcp-keys", "Destination": "/run/secrets"}],
            "NetworkSettings": {"Networks": {"f2b-e1_default": {}}}}  # fmt: skip
        self.reply({"inspect cid-mcp-server": (json.dumps([info]), "", 0), "port ": ("127.0.0.1:9\n", "", 0)})
        envs: list[str] = []
        real_run = self.inspector._run

        def spy(argv: list[str], **kw: object) -> str:
            if argv[0] == "run":
                envs.append(Path(argv[argv.index("--env-file") + 1]).read_text())
            return real_run(argv, **kw)  # type: ignore[arg-type]

        self.inspector._run = spy  # type: ignore[method-assign]
        with self.assertRaises(e2e_h4.StepError):  # el puerto 9 no responde: no espera más de lo pedido
            self.inspector.capacity_mcp_start("abc", 1 << 26, 0.5)
        run = next(argv for argv, _ in self.runs() if argv[0] == "run")
        self.assertEqual(run[:6], ["run", "-d", "--name", "f2b-e1-almacen-mcp-abc", "--network", "f2b-e1_default"])
        self.assertIn("f2b-e1_mcp-keys:/run/secrets:ro", run)
        self.assertIn("127.0.0.1::8100", run)
        self.assertNotIn("label=com.docker.compose.project=f2b-e1", " ".join(run))  # fuera del proyecto de compose
        env = dict(line.split("=", 1) for line in envs[0].splitlines())
        self.assertEqual(env["BAAS_LOCAL_CAPACITY_BYTES"], str(1 << 26))
        self.assertEqual(env["BAAS_LOCAL_DIR"], "/data/local")
        self.assertEqual(env["AWS_SECRET_ACCESS_KEY"], "secreto")
        self.assertNotIn("BAAS_SEED_DIR", env)
        self.assertNotIn("PATH", env)
        self.inspector.capacity_mcp_stop()
        self.assertEqual(self.runs()[-1][0], ["rm", "-f", "-v", "f2b-e1-almacen-mcp-abc"])
        self.assertFalse(any(Path(tempfile.gettempdir()).glob("baas-e2e-mcp-*/mcp.env")))

    def capacity_info(self) -> dict[str, object]:
        return {"Image": "sha256:mcp", "Config": {"Env": ["BAAS_S3_BUCKET=b"]},
                "Mounts": [{"Type": "volume", "Name": "f2b-e1_mcp-keys", "Destination": "/run/secrets"}],
                "NetworkSettings": {"Networks": {"f2b-e1_default": {}}}}  # fmt: skip

    def test_capacity_mcp_is_removed_when_its_start_fails_after_run(self) -> None:
        info = json.dumps([self.capacity_info()])
        for port_out in ("", "basura\n"):  # sin puerto publicado (antes IndexError) y puerto no numérico
            self.log.unlink(missing_ok=True)
            self.reply({"inspect cid-mcp-server": (info, "", 0), "port ": (port_out, "", 0)})
            with self.assertRaises(e2e_h4.StepError):
                self.inspector.capacity_mcp_start("abc", 1 << 26, 0.5)
            argvs = [argv for argv, _ in self.runs()]
            self.assertTrue(any(a[0] == "run" for a in argvs))
            self.assertEqual(argvs[-1], ["rm", "-f", "-v", "f2b-e1-almacen-mcp-abc"], port_out)
            self.assertIsNone(self.inspector._capacity_name)

    def test_capacity_mcp_is_removed_when_healthz_never_answers(self) -> None:
        info = json.dumps([self.capacity_info()])
        self.reply({"inspect cid-mcp-server": (info, "", 0), "port ": ("127.0.0.1:9\n", "", 0)})
        with self.assertRaises(e2e_h4.StepError):
            self.inspector.capacity_mcp_start("abc", 1 << 26, 0.5)
        self.assertEqual(self.runs()[-1][0], ["rm", "-f", "-v", "f2b-e1-almacen-mcp-abc"])


# --- 9.8 y 12.5 con el MCP en el Volume o en S3 (dónde guarda una organización) -----------------------------------


class FakeTenants:
    """El cliente S3 de `E2EH4` para 9.1, 9.4 y 9.8: tenants con foto y claves de cada uno, que la prueba cambia."""

    def __init__(self, tenants: set[str], keys: dict[str, list[str]] | None = None) -> None:
        self.current = set(tenants)
        self.keys = keys or {}

    def tenants(self) -> set[str]:
        return set(self.current)

    def list_keys(self, prefix: str = "") -> list[str]:
        return [k for keys in self.keys.values() for k in keys if k.startswith(prefix)]


class FakeMcpInspector:
    """Lo que 9.1, 9.8 y 12.5 preguntan al inspector sobre el MCP."""

    def __init__(self, *, bucket: bool, dirs: list[str], quarantine: list[str] | None = None) -> None:
        self.bucket, self.dirs, self.quarantine = bucket, dirs, quarantine or []

    def mcp_env(self) -> dict[str, str]:
        return {"BAAS_S3_BUCKET": "baas-dev-mcp"} if self.bucket else {}

    def mcp_org_dirs(self) -> list[str]:
        return list(self.dirs)

    def mcp_quarantine(self) -> list[str]:
        return list(self.quarantine)


def log_keys(tenant: str, n: int) -> list[str]:
    return [f"tenants/{tenant}/{SNAP}", f"tenants/{tenant}/obj/{T}"] + [
        f"tenants/{tenant}/log/{str(i).zfill(20)}" for i in range(1, n + 1)
    ]


SNAP = "snap/" + "0" * 20
U = "f" * 32


class PlacementTest(unittest.TestCase):
    def test_locate_volume_s3_and_the_ambiguous_cases(self) -> None:
        self.assertEqual(alm.locate("acme", ["acme", "otra"], None, set()).backend, "volume")
        self.assertEqual(alm.locate("acme", ["acme"], {T}, {T, U}).backend, "volume", "el directorio manda")
        self.assertEqual(alm.locate("acme", [], {T}, {T, U}), alm.Placement("s3", U))
        with self.assertRaises(e2e_h4.StepError):
            alm.locate("acme", [], None, set())  # sin directorio y sin bucket
        with self.assertRaises(e2e_h4.StepError):
            alm.locate("acme", [], {T}, {T})  # ningún tenant nuevo
        with self.assertRaises(e2e_h4.StepError):
            alm.locate("acme", [], set(), {T, U})  # dos: no se sabe cuál es

    def test_tenant_logs_counts_only_diary_entries(self) -> None:
        s3 = FakeTenants({T}, {T: log_keys(T, 3), U: log_keys(U, 5)})
        self.assertEqual(alm.tenant_logs(s3, T), 3)  # type: ignore[arg-type]
        self.assertEqual(alm.tenant_logs(s3, "a" * 32), 0)  # type: ignore[arg-type]

    def e2e(self, insp: FakeMcpInspector, s3: FakeTenants) -> e2e_h4.E2EH4:
        e2e = e2e_h4.E2EH4(e2e_h4.parse_args(["--inspect", "podman"]), insp, "qwertyuiop")  # type: ignore[arg-type]
        e2e._s3 = s3  # type: ignore[assignment]
        return e2e

    def test_with_a_bucket_the_new_tenant_is_found_and_without_it_the_volume(self) -> None:
        s3 = FakeTenants({T})
        e2e = self.e2e(FakeMcpInspector(bucket=True, dirs=[]), s3)
        before = e2e.tenants_if_bucket()
        self.assertEqual(before, {T})
        s3.current.add(U)
        self.assertEqual(e2e.placement("acme", before), alm.Placement("s3", U))
        e2e = self.e2e(FakeMcpInspector(bucket=False, dirs=["acme"]), s3)
        self.assertIsNone(e2e.tenants_if_bucket())
        self.assertEqual(e2e.placement("acme", None).backend, "volume")
        missing = e2e_h4.E2EH4(e2e_h4.parse_args([]), e2e_h4.MissingInspector("sin motor"), "qwertyuiop")
        self.assertIsNone(missing.tenants_if_bucket(), "MissingInspector no cuenta como inspector")

    def test_placement_without_a_real_inspector_is_a_step_error_saying_how_to_continue(self) -> None:
        missing = e2e_h4.E2EH4(e2e_h4.parse_args([]), e2e_h4.MissingInspector("sin motor"), "qwertyuiop")
        with self.assertRaises(e2e_h4.StepError) as ctx:
            missing.placement("acme", None)
        self.assertIn("--inspect", str(ctx.exception))
        none = e2e_h4.E2EH4(e2e_h4.parse_args(["--inspect", "none"]), None, "qwertyuiop")
        with self.assertRaises(e2e_h4.StepError) as ctx:
            none.placement("acme", None)
        self.assertIn("--inspect", str(ctx.exception))

    def test_quarantine_in_the_volume_still_needs_the_quarantine_entry(self) -> None:
        insp = FakeMcpInspector(bucket=True, dirs=[], quarantine=["acme-20261202T120000Z"])
        e2e = self.e2e(insp, FakeTenants({T}))
        e2e.org_place = alm.Placement("volume")
        self.assertEqual(e2e.quarantine_problems(insp, "acme"), [])  # type: ignore[arg-type]
        insp.quarantine = ["otra-20261202T120000Z"]
        self.assertTrue(any(".quarantine/" in p for p in e2e.quarantine_problems(insp, "acme")))  # type: ignore[arg-type]
        insp.dirs = ["acme"]
        self.assertTrue(any("sigue en su sitio" in p for p in e2e.quarantine_problems(insp, "acme")))  # type: ignore[arg-type]

    def test_quarantine_in_s3_needs_a_new_diary_entry_and_no_volume_directory(self) -> None:
        s3 = FakeTenants({U}, {U: log_keys(U, 4)})
        insp = FakeMcpInspector(bucket=True, dirs=[])  # sin nada en .quarantine/: con S3 no se exige
        e2e = self.e2e(insp, s3)
        e2e.org_place = alm.Placement("s3", U, logs=4)
        problems = e2e.quarantine_problems(insp, "acme")  # type: ignore[arg-type]
        self.assertTrue(any("diario" in p for p in problems), "sin entrada nueva, la baja no se anotó")
        s3.keys[U] = log_keys(U, 5)
        self.assertEqual(e2e.quarantine_problems(insp, "acme"), [])  # type: ignore[arg-type]
        insp.dirs = ["acme"]
        self.assertTrue(any("sigue en su sitio" in p for p in e2e.quarantine_problems(insp, "acme")))  # type: ignore[arg-type]

    def test_without_knowing_where_it_was_the_quarantine_cannot_pass(self) -> None:
        insp = FakeMcpInspector(bucket=False, dirs=[], quarantine=["acme-20261202T120000Z"])
        e2e = self.e2e(insp, FakeTenants(set()))
        self.assertTrue(e2e.quarantine_problems(insp, "acme"))  # type: ignore[arg-type]


class ArgsTest(unittest.TestCase):
    def test_s3_defaults_follow_the_dev_stack(self) -> None:
        with mock.patch.dict(os.environ, {"BAAS_DEV_S3_PORT": "28133"}, clear=False):
            ns = e2e_h4.parse_args([])
        self.assertEqual(ns.s3_url, "http://127.0.0.1:28133")
        self.assertEqual((ns.s3_bucket, ns.s3_region), ("baas-dev-mcp", "us-east-1"))
        self.assertEqual((ns.s3_access_key, ns.s3_secret_key), (alm.DEV_S3_KEY, alm.DEV_S3_SECRET))
        self.assertIn("almacen", e2e_h4.GROUPS)


# --- alm.2 (versionado) y alm.3 (limpieza si falla a mitad) ---------------------------------------------


class AlmacenGroupBase(unittest.TestCase):
    def group(self, s3: object, insp: object) -> alm.AlmacenGroup:
        g = object.__new__(alm.AlmacenGroup)
        g.s3 = s3  # type: ignore[assignment]
        g.inspector = lambda: insp  # type: ignore[method-assign,assignment]
        g.nonce = "abc123"
        return g


class VersioningTest(AlmacenGroupBase):
    def test_alm2_fails_when_the_bucket_is_not_versioned(self) -> None:
        for status in ("Suspended", ""):
            s3 = mock.Mock()
            s3.versioning.return_value = status
            with self.assertRaises(e2e_h4.StepError, msg=status) as ctx:
                self.group(s3, None)._no_plaintext(mock.Mock())
            self.assertIn("versionado", str(ctx.exception))
            self.assertIn("Enabled", str(ctx.exception))


class MigrateCleanupTest(AlmacenGroupBase):
    def run_migrate(self, migrated: list[str]) -> mock.Mock:
        insp = mock.Mock()
        insp.mcp_env.return_value = {"BAAS_S3_BUCKET": "b"}
        insp.mcp_org_dirs.return_value = []
        insp.mcp_migrated_dirs.return_value = migrated
        g = self.group(mock.Mock(), insp)
        org = mock.Mock(slug="alm-abc123-vol")
        g.admin_org = lambda label: contextlib.nullcontext(org)  # type: ignore[method-assign,assignment]
        g._migrate = mock.Mock(side_effect=e2e_h4.StepError("falla a mitad"))  # type: ignore[method-assign]
        with self.assertRaises(e2e_h4.StepError):
            g.migrate()
        return insp

    def test_a_failure_after_migrating_runs_cleanup_for_its_own_organization_only(self) -> None:
        insp = self.run_migrate(["alm-abc123-vol", "otra-org"])
        insp.mcp_migrate.assert_called_once_with("--cleanup", "alm-abc123-vol")

    def test_nothing_to_clean_when_it_never_migrated(self) -> None:
        insp = self.run_migrate(["otra-org"])
        insp.mcp_migrate.assert_not_called()


if __name__ == "__main__":
    unittest.main()

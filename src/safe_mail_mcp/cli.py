import argparse
import json
import sys
import time


class ProgressBar:
    """Barra simple en stderr: etapa, porcentaje, velocidad y tiempo restante."""

    def __init__(self, width: int = 30):
        self.width = width
        self.stage = None
        self.t0 = 0.0
        self.active = False

    def __call__(self, stage: str, done: int, total: int | None) -> None:
        now = time.monotonic()
        if stage != self.stage:
            self.finish()
            self.stage, self.t0 = stage, now
        self.active = True
        if total is None:
            line = f"{stage}: {done:,} mensajes"
        else:
            frac = done / total if total else 1.0
            fill = int(self.width * frac)
            elapsed = now - self.t0
            rate = done / elapsed if elapsed > 0 else 0
            eta = (total - done) / rate if rate > 0 else 0
            line = (
                f"{stage}: [{'█' * fill}{'░' * (self.width - fill)}] {frac:6.1%} "
                f"{done:,}/{total:,}  {rate:4.0f}/s  quedan {_fmt(eta)}"
            )
        print(f"\r{line}\033[K", end="", file=sys.stderr, flush=True)

    def finish(self) -> None:
        if self.active:
            print(file=sys.stderr)
            self.active = False


def _fmt(sec: float) -> str:
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"


def _sync_loop(interval: int) -> None:
    """Bucle para el Pi: sincroniza cada cuenta (completa si falta, luego incremental) cada `interval`
    segundos. Un fallo en una cuenta no impide sincronizar las demás."""
    from . import providers, store
    from .errors import AuthRequired, SyncBusy

    def log(msg):
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)

    last = {"n": -1}
    tag_now = {"t": ""}

    def progress(stage, done, total):
        # Una línea cada 500 mensajes, para seguir el avance con `docker compose logs -f`
        if total and (done // 500 != last["n"] or done == total):
            last["n"] = done // 500
            log(f"{tag_now['t']}{stage}: {done:,}/{total:,} ({done / total:.0%})")

    several = len(providers.PROVIDERS) > 1
    while True:
        for prov in providers.PROVIDERS.values():
            tag = f"[{prov.account}] " if several else ""
            last["n"] = -1  # progress lines start again for each account
            tag_now["t"] = tag
            try:
                con = store.connect()
                res = prov.sync(prov.client(), con, max_fetch=10**9, progress=progress)
                log(f"{tag}sync ok: {json.dumps(res, ensure_ascii=False)}")
            except SyncBusy:
                log(f"{tag}otra sincronización en curso; se reintenta en el próximo ciclo")
            except AuthRequired as e:
                log(f"{tag}ERROR de autenticación: {e}")
            except Exception as e:  # red caída, cuota, etc.: seguir intentando
                log(f"{tag}ERROR: {type(e).__name__}: {e}")
        time.sleep(interval)


def _outlook(cmd: str) -> None:
    from . import graph, outlook_auth, outlook_check
    from .config import OUTLOOK_SCOPES

    if cmd == "auth":
        info = outlook_auth.authorize()
        # Microsoft may return scopes with the Graph prefix (https://graph.microsoft.com/Mail.ReadWrite).
        granted = {s.rsplit("/", 1)[-1].lower() for s in info["scopes"].split()}
        print(f"✔ Outlook signed in: {info['username']}")
        for scope in OUTLOOK_SCOPES:
            print(f"  {'✔' if scope.lower() in granted else '✘'} {scope}")
        print(f"  {'✔' if info['refresh_token'] else '✘'} offline_access (refresh token saved)")
        return
    outlook_auth.access_token()  # fail fast with the sign-in hint instead of six failed checks
    client = graph.GraphClient(outlook_auth.access_token, log=lambda m: print(m, file=sys.stderr, flush=True))
    print(json.dumps(outlook_check.run(client), ensure_ascii=False, indent=1))


def main() -> None:
    p = argparse.ArgumentParser(prog="safe-mail-mcp")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth", help="Sign in (Gmail opens the browser; Outlook prints a code to enter on any device)"
                   ).add_argument("provider", choices=["gmail", "outlook"])
    sub.add_parser("outlook-check", help="Read-only checks of the Outlook account (counts and formats only)")
    sub.add_parser("sync", help="Full sync with progress (Ctrl+C is safe: it resumes)").add_argument(
        "provider", choices=["gmail", "outlook"])
    sub.add_parser("status", help="Estado del índice local")
    rl = sub.add_parser("rules", help="Saved rules: list, export to JSON, import from JSON (never touches Gmail)")
    rl.add_argument("action", choices=["list", "export", "import"])
    rl.add_argument("file", nargs="?", help="JSON file for import (export prints to stdout)")
    sv = sub.add_parser("serve", help="Arrancar el servidor MCP (stdio local, o --http remoto con OAuth)")
    sv.add_argument("--http", action="store_true", help="Modo remoto: HTTP + verificación de tokens OAuth")
    sl = sub.add_parser("sync-loop", help="Sincronizar periódicamente (para el servidor remoto)")
    sl.add_argument("--interval", type=int, default=900, help="Segundos entre sincronizaciones (default 900)")
    args = p.parse_args()

    if args.cmd == "serve":
        if args.http:
            from .remote import main as remote_main
            remote_main()
        else:
            from .server import mcp
            mcp.run()
        return

    if args.cmd == "sync" and args.provider == "outlook":
        from . import providers, store
        from .errors import AuthRequired, SyncBusy
        prov = providers.get("outlook")
        bar = ProgressBar()
        try:
            res = prov.sync(prov.client(), store.connect(), max_fetch=10**9, progress=bar)
        except (AuthRequired, SyncBusy) as e:
            bar.finish()
            print(f"✘ {e}", file=sys.stderr)
            sys.exit(1)
        except KeyboardInterrupt:
            bar.finish()
            print("Interrupted. What was downloaded is saved; run it again to continue.", file=sys.stderr)
            sys.exit(130)
        bar.finish()
        print(json.dumps(res, ensure_ascii=False))
        return

    if args.cmd == "outlook-check" or (args.cmd == "auth" and args.provider == "outlook"):
        from .errors import AuthRequired
        try:
            _outlook(args.cmd)
        except AuthRequired as e:
            print(f"✘ {e}", file=sys.stderr)
            sys.exit(1)
        return

    from . import gmail, store

    if args.cmd == "auth":
        gmail.authorize()  # siempre pide autorización nueva, aunque ya haya un token válido
        svc = gmail.service()
        prof = gmail.execute(svc.users().getProfile(userId="me"))
        print(f"✔ Gmail autorizado: {prof['emailAddress']} ({prof['messagesTotal']} mensajes)")
        granted = set(gmail.get_credentials().scopes or [])
        from .config import GMAIL_SCOPES
        for scope in GMAIL_SCOPES:
            print(f"  {'✔' if scope in granted else '✘'} {scope.rsplit('/', 1)[-1]}")
        if not set(GMAIL_SCOPES) <= granted:
            print("  Falta un permiso: en la pantalla de Google hay que marcar todas las casillas. Vuelve a ejecutar.")
    elif args.cmd == "sync":
        svc = gmail.service()
        con = store.connect()
        bar = ProgressBar()
        # Una sola pasada; cada lote se guarda, así que Ctrl+C es seguro y al relanzar continúa.
        try:
            res = gmail.sync(svc, con, max_fetch=10**9, progress=bar)
        except KeyboardInterrupt:
            bar.finish()
            print("Interrumpido. Lo descargado quedó guardado; vuelve a ejecutar para continuar.", file=sys.stderr)
            sys.exit(130)
        bar.finish()
        print(json.dumps(res, ensure_ascii=False))
    elif args.cmd == "sync-loop":
        _sync_loop(args.interval)
    elif args.cmd == "rules":
        from . import rules
        con = store.connect()
        if args.action == "export":
            print(json.dumps(rules.export(con), ensure_ascii=False, indent=1))
        elif args.action == "import":
            if not args.file:
                p.error("rules import needs a JSON file")
            with open(args.file, encoding="utf-8") as fh:
                print(json.dumps(rules.import_(con, json.load(fh)), ensure_ascii=False))
        else:
            for r in rules.load(con):
                print(f"{r.priority:>4}  {'on ' if r.enabled else 'off'}  {r.name}")
    elif args.cmd == "status":
        from .server import index_status
        print(json.dumps(index_status(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

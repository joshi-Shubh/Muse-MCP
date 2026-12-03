#!/usr/bin/env python3
"""muse-mcp command-line client for your personal muse.ai agent. No browser needed (after cookie export).

Setup:
  1. Log in to https://muse.ai/ in Chrome (Auth profile).
  2. muse-mcp auth export   # saves session cookies locally (chmod 600)

Then: muse-mcp status | muse-mcp threads | muse-mcp history | muse-mcp send "hello" | ...
"""
import argparse
import json
import os
import shutil
import sys
import time

from muse_mcp import accounts
from muse_mcp.config import CONFIG_DIR, COOKIES_FILE, load_config

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from muse import Gateway, AuthError, GatewayError, load_cookies  # noqa: E402


def connect(cfg):
    path = cfg["cookies_file"]
    acct = accounts.current()
    export = f"muse-mcp auth export --account {acct.name}" if acct is not None else "muse-mcp auth export"
    if not os.path.exists(path):
        raise AuthError(f"no cookies file at {path}; log in to muse.ai in Chrome and run `{export}`")
    cookies = load_cookies(path)
    if not cookies.strip():
        raise AuthError(f"cookies file {cfg['cookies_file']} is empty; run `muse-mcp auth export`")
    # Through the same door as the MCP tools: a sleeping VM (HTTP 502) is woken and waited for, and a login that has
    # turned into a different Muse account than the pinned one is refused before anything is sent.
    from muse_mcp.client import MuseClient           # here: muse_mcp.client itself imports this module
    client = MuseClient(config_loader=lambda: cfg, gateway_factory=lambda *a, **k: Gateway(*a, **k),
                        notice=lambda text: print(text, file=sys.stderr))
    gateway, _info = client._open_gateway(cookies, cfg)
    client._check_pin(gateway, cfg)
    return gateway


def out(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _browser_run(argv):
    """Run agent-browser, parsing its JSON envelope. NOTE: it exits 0 even
    on failure, reporting {"success": false, "error": ...} on stdout."""
    import subprocess
    argv = list(argv)
    # Windows cannot start an npm shim such as agent-browser.cmd by its bare name (WinError 2), although
    # shutil.which finds it: run it by the full path that which returns.
    exe = shutil.which(argv[0])
    if exe:
        argv[0] = exe
    try:
        # agent-browser writes UTF-8 (page titles and URLs can hold any character). Without an explicit encoding
        # Windows decodes with its code page (cp1252), the reader thread fails and stdout comes back as None.
        r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError as exc:
        raise RuntimeError(f"could not start {argv[0]}: {exc}")
    stdout = r.stdout or ""
    if r.returncode != 0:
        raise RuntimeError((r.stderr or stdout)[:200] or f"exit {r.returncode}")
    try:
        doc = json.loads(stdout)
    except json.JSONDecodeError:
        raise RuntimeError(stdout[:200] or (r.stderr or "")[:200] or "empty output")
    if isinstance(doc, dict) and doc.get("success") is False:
        raise RuntimeError(str(doc.get("error") or "unknown error")[:200])
    return doc.get("data", {}) if isinstance(doc, dict) else doc


def _browser_cookies(headed):
    """Read the cookie jar via agent-browser. Headed auto-connect attaches
    to the user's real Chrome; plain mode uses a fresh browser (no login)."""
    base = ["agent-browser"] + (["--headed", "--auto-connect"] if headed else [])
    last_err = "unknown error"
    for _ in range(3):
        try:
            if headed:
                # Cookies follow the active tab: focus a muse.ai tab first,
                # else the export comes back empty even when logged in.
                data = _browser_run(base + ["tab", "list", "--json"])
                tabs = data.get("tabs", []) if isinstance(data, dict) else []
                muse_tabs = [t for t in tabs
                             if isinstance(t, dict) and "muse.ai" in (t.get("url") or "")
                             and (t.get("id") or t.get("tabId"))]
                if not muse_tabs:
                    return None, "no muse.ai tab open in Chrome"
                _browser_run(base + ["tab", muse_tabs[0].get("id") or muse_tabs[0]["tabId"]])
            data = _browser_run(base + ["cookies", "get", "--json"])
            jar = data.get("cookies", []) if isinstance(data, dict) else []
            return [c for c in jar if "muse.ai" in c.get("domain", "")], None
        except RuntimeError as e:
            last_err = str(e)
            time.sleep(2)
    return None, last_err


def cmd_auth_export(_args):
    if shutil.which("agent-browser") is None:
        print("auth export requires agent-browser; install it with `npm i -g agent-browser`", file=sys.stderr)
        sys.exit(1)
    acct = accounts.current()           # set with --account when accounts are configured
    config_dir, cookies_path = (acct.config_dir, acct.cookies_file) if acct else (CONFIG_DIR, COOKIES_FILE)
    os.makedirs(config_dir, exist_ok=True)
    jar, err = _browser_cookies(headed=True)
    if jar is None and err != "no muse.ai tab open in Chrome":
        # Headed attach failed (no Chrome, old agent-browser, ...): a plain
        # browser shares no login, so this is a last resort at best.
        jar, err = _browser_cookies(headed=False)
    if jar is None:
        print(f"cookie export failed: {err}", file=sys.stderr)
        print("is Chrome running with muse.ai open?", file=sys.stderr)
        print("alternative: export cookies by hand, see README Setup.", file=sys.stderr)
        sys.exit(1)
    # Never clobber a working login with an empty or logged-out jar.
    if not any(c["name"] == "hatch_sess" for c in jar):
        print("refusing to overwrite cookies: no hatch_sess in export "
              "(are you logged in to muse.ai?). Existing file left intact.",
              file=sys.stderr)
        sys.exit(1)
    lines = ["# Netscape HTTP Cookie File"]
    for c in jar:
        dom = c["domain"]
        lines.append("\t".join([
            dom, "TRUE" if dom.startswith(".") else "FALSE", c.get("path", "/"),
            "TRUE" if c.get("secure") else "FALSE",
            str(int(c.get("expires", 0) or 0)), c["name"], c["value"],
        ]))
    backed_up = os.path.exists(cookies_path)
    if backed_up:
        os.replace(cookies_path, cookies_path + ".bak")
    with open(cookies_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(cookies_path, 0o600)
    if acct is not None and acct.expect_vm_id:
        # This account is pinned to one Muse account: make sure the browser really was logged in to that one.
        probe = accounts._probe(acct)
        error = probe.get("error") or {}
        if not probe.get("reachable") and error.get("code") == "ACCOUNT_MISMATCH":
            if backed_up:
                os.replace(cookies_path + ".bak", cookies_path)
            else:
                os.remove(cookies_path)
            print(f"refusing to save: Chrome is logged in to a different Muse account than {acct.name!r}. "
                  "The old login was put back. Log in to the right account in Chrome and run this again.",
                  file=sys.stderr)
            sys.exit(1)
    suffix = f" for account {acct.name!r}" if acct is not None else ""
    print(f"saved {len(jar)} muse.ai cookies to {cookies_path}{suffix}")
    if acct is not None and not acct.expect_vm_id:
        print(f"tip: `muse-mcp accounts check --pin` records which Muse account {acct.name!r} is, "
              "so a login from the wrong account is refused later.")


def cmd_status(_args):
    gw = connect(load_config())
    try:
        from muse import fetch_access_token  # noqa
        sess = gw.call_json("sessions.list")
        unread = gw.call_json("chat.unread_count")
        ident = gw.call_json("identity")
        out({"vm_id": gw.vm_id, "sessions": len(sess.get("sessions", [])),
             "unread": unread, "identity": ident})
    finally:
        gw.close()


def cmd_threads(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("sessions.list")
        rows = [{
            "session_id": s.get("session_id"),
            "title": s.get("title"),
            "thread": s.get("is_thread"),
            "pinned": s.get("pinned"),
            "archived": s.get("archived"),
            "updated": time.strftime("%Y-%m-%d %H:%M", time.localtime(s.get("updated_at_ms", 0) / 1000)),
        } for s in d.get("sessions", [])]
        if args.archived is False:
            rows = [r for r in rows if not r["archived"]]
        out(rows)
    finally:
        gw.close()


def fmt_event(e):
    p = e.get("payload", {}) if isinstance(e.get("payload"), dict) else {}
    role = p.get("role") or e.get("event_name")
    text = p.get("display_text") or p.get("content") or ""
    return {"seq": e.get("seq"), "role": role,
            "message_id": p.get("message_id") or e.get("message_id"),
            "text": text}


def cmd_history(args):
    gw = connect(load_config())
    try:
        params = {"limit": args.limit}
        if args.thread:
            params["session_id"] = args.thread
        d = gw.call_json("chat.history", body=params)
        events = d.get("chat_events", [])
        if args.raw:
            out(d)
            return
        out([fmt_event(e) for e in events if (e.get("payload", {}) or {}).get("display_text")
             or (e.get("payload", {}) or {}).get("content")])
    finally:
        gw.close()


def is_reply(ev, baseline):
    """True for a genuine assistant reply (not a proactive push).

    In history, genuine replies are message.assistant events with an empty
    reply_to_message_id; proactive pushes (Telegram drafts, background task
    updates) are self-referential there.
    """
    if ev.get("event_name") != "message.assistant":
        return False
    if (ev.get("seq") or 0) <= baseline:
        return False
    p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
    if (ev.get("reply_to_message_id") or p.get("reply_to_message_id")):
        return False
    if not (p.get("display_text") or p.get("content")):
        return False
    if "display_text_ready" in p and not p["display_text_ready"]:
        return False
    return True


def cmd_send(args):
    cfg = load_config()
    gw = connect(cfg)
    try:
        params = {"items": [{"type": "text", "text": args.text}],
                  "node_id": cfg["node_id"], "capabilities": {}}
        if args.thread:
            params["session_id"] = args.thread
        # chat.history without session_id reads the main chat; with it, the
        # thread. Either way the scope matches where the reply will land.
        scope = {"session_id": args.thread} if args.thread else {}
        baseline = 0
        try:
            h = gw.call_json("chat.history", body={"limit": 1, **scope})
            evs = h.get("chat_events", [])
            if evs:
                baseline = max(e.get("seq", 0) for e in evs)
        except (GatewayError, TimeoutError):
            pass
        stream_sid = gw._open("chat.stream", body=params)
        if not args.wait:
            out({"sent": True, "stream": stream_sid,
                 "note": "fire-and-forget; check `muse-mcp history` for the reply"})
            return

        # The reply is picked up by polling history, not by watching the
        # live stream: threaded replies never arrive as live events, live
        # chat events use delta.* shapes (not message.*), and only the
        # history shape carries the reply_to discriminator that tells
        # genuine replies apart from proactive pushes. Sequential unary
        # calls also mean a single frame consumer: no Noise races, ever.
        reply, deadline = None, time.time() + args.wait
        while time.time() < deadline and reply is None:
            try:
                h = gw.call_json("chat.history", body={"limit": 10, **scope})
            except (GatewayError, TimeoutError):
                time.sleep(4)
                continue
            for ev in sorted(h.get("chat_events", []), key=lambda e: e.get("seq", 0)):
                if is_reply(ev, baseline):
                    reply = fmt_event(ev)
                    break
            if reply is None:
                time.sleep(4)
        result = {"sent": True, "stream": stream_sid}
        if reply:
            result["reply"] = reply
        else:
            result["note"] = f"no assistant reply within {args.wait}s; check `muse-mcp history`"
        out(result)
    finally:
        gw.close()


def cmd_watch(args):
    gw = connect(load_config())
    try:
        recs = gw.subscribe_json("chat.subscribe", body={"capabilities": {}},
                                 max_records=args.n, idle_timeout=8,
                                 overall_timeout=args.timeout)
        for ev in recs:
            et = ev.get("event", ev.get("type"))
            if et in ("agent.status",) and not args.all:
                continue
            p = ev.get("payload", {}) if isinstance(ev.get("payload"), dict) else {}
            row = {"event": et, "seq": ev.get("seq")}
            for k in ("display_text", "content", "text", "activity_text", "status"):
                if p.get(k):
                    row[k] = str(p[k])[:300]
            print(json.dumps(row, ensure_ascii=False), flush=True)
    finally:
        gw.close()


def cmd_feed(args):
    gw = connect(load_config())
    try:
        d = gw.call_json("feed.list", query={"limit": args.limit} if args.limit else None)
        if args.raw:
            out(d); return
        rows = []
        for day in d.get("days", []):
            for ed in day.get("editions", []):
                for u in ed.get("units", []):
                    rows.append({"id": u.get("unit_id"),
                                 "title": u.get("title"),
                                 "date": day.get("local_date"),
                                 "edition": ed.get("kind")})
        out(rows[:args.limit] if args.limit else rows)
    finally:
        gw.close()


def cmd_feed_status(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.status"))
    finally:
        gw.close()


def cmd_feed_react(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.unit.reaction", path_params={"unit_id": args.unit},
                         body={"reaction": args.reaction}))
    finally:
        gw.close()


def cmd_feed_prompt(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("feed.prompt.get"))
    finally:
        gw.close()


def cmd_goals(_args):
    gw = connect(load_config())
    try:
        d = gw.call_json("goals.list")
        out([{"id": g.get("id") or g.get("goal_id"), "title": g.get("title"),
              "status": g.get("status"), "subtitle": g.get("subtitle")}
             for g in d.get("goals", [])])
    finally:
        gw.close()


def cmd_goal(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("goals.get", path_params={"id": args.id}))
    finally:
        gw.close()


def cmd_ideas(_args):
    gw = connect(load_config())
    try:
        d = gw.call_json("api.idea-cards.list")
        rows = []
        for s in d.get("sections", []):
            for c in s.get("cards", s.get("ideas", [])):
                rows.append({"id": c.get("id") or c.get("ideaCardId"),
                             "title": c.get("title"), "section": s.get("title")})
        out(rows)
    finally:
        gw.close()


def cmd_idea(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("api.idea-cards.detail", path_params={"ideaCardId": args.id}))
    finally:
        gw.close()


def cmd_idea_exec(args):
    gw = connect(load_config())
    try:
        body = {"ideaCardId": args.id, "mode": "full"}
        if args.thread:
            body["session_id"] = args.thread
        out(gw.call_json("api.idea-cards.execute", path_params={"ideaCardId": args.id}, body=body))
    finally:
        gw.close()


def cmd_unread(_args):
    gw = connect(load_config())
    try:
        out(gw.call_json("chat.unread_count"))
    finally:
        gw.close()


def cmd_seen(args):
    gw = connect(load_config())
    try:
        out(gw.call_json("chat.mark_seen", path_params={"thread_id": args.thread}))
    finally:
        gw.close()


def cmd_session_start(args):
    gw = connect(load_config())
    try:
        params = {"origin": "fresh", "lifecycle": "persistent"}
        if args.title:
            params["title"] = args.title
        out(gw.call_json("session.start",
                         body={"method": "/api/session/start", "params": params}))
    finally:
        gw.close()


def cmd_session_op(kind):
    def run(args):
        gw = connect(load_config())
        try:
            if kind == "rename":
                body = {"session_id": args.id, "title": args.title}
            else:
                body = {"method": f"/api/session/{kind}", "session_id": args.id}
            out(gw.call_json(f"session.{kind}", body=body))
        finally:
            gw.close()
    return run


def cmd_wake(args):
    """Wake the VM and wait until it accepts connections (the same logic the MCP tools use)."""
    from muse_mcp.client import MuseClient          # imported here: muse_mcp.client itself imports this module
    result = MuseClient().wake(wait_seconds=args.wait)
    out(result)
    if not result.get("ok"):
        sys.exit(1)


def cmd_raw(args):
    from muse import ROUTES
    if args.method not in ROUTES:
        print(f"unknown method '{args.method}' (see routes.json for the 258 known methods)",
              file=sys.stderr)
        sys.exit(2)
    try:
        body = json.loads(args.body) if args.body else None
    except json.JSONDecodeError as e:
        print(f"invalid --body JSON: {e}", file=sys.stderr)
        sys.exit(2)
    pp = {}
    for kv in (args.param or []):
        if "=" not in kv:
            print(f"bad --param '{kv}': expected k=v", file=sys.stderr)
            sys.exit(2)
        k, v = kv.split("=", 1)
        pp[k] = v
    gw = connect(load_config())
    try:
        data = gw.request(args.method, path_params=pp or None, body=body,
                          query=None, timeout=args.timeout)
        try:
            out(json.loads(data) if data else {})
        except json.JSONDecodeError:
            print(data.decode("utf-8", "replace"))
    finally:
        gw.close()


def main():
    ap = argparse.ArgumentParser(prog="muse-mcp", description="CLI for your personal muse.ai agent")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("auth", help="auth helpers"); a = p.add_subparsers(dest="op", required=True)
    a.add_parser("export", help="export Chrome session cookies for the CLI").set_defaults(fn=cmd_auth_export)

    sub.add_parser("status", help="VM, session count, unread, identity").set_defaults(fn=cmd_status)
    sub.add_parser("doctor", help="check Muse authentication and VM status").set_defaults(fn=cmd_status)
    p = sub.add_parser("threads", help="list chats and side chats")
    p.add_argument("--all", dest="archived", action="store_true", help="include archived")
    p.set_defaults(fn=cmd_threads)
    p = sub.add_parser("history", help="read chat messages")
    p.add_argument("--thread", default=None); p.add_argument("--limit", type=int, default=10)
    p.add_argument("--raw", action="store_true"); p.set_defaults(fn=cmd_history)
    p = sub.add_parser("send", help="send the agent a message")
    p.add_argument("text"); p.add_argument("--thread", default=None)
    p.add_argument("--wait", type=int, default=90, help="seconds to wait for reply (0 = don't)")
    p.set_defaults(fn=cmd_send)
    p = sub.add_parser("watch", help="tail live agent events")
    p.add_argument("--timeout", type=int, default=60); p.add_argument("--n", type=int, default=50)
    p.add_argument("--all", action="store_true"); p.set_defaults(fn=cmd_watch)
    p = sub.add_parser("feed", help="list feed units")
    p.add_argument("--limit", type=int, default=None); p.add_argument("--raw", action="store_true")
    p.set_defaults(fn=cmd_feed)
    sub.add_parser("feed-status", help="feed refresh status").set_defaults(fn=cmd_feed_status)
    p = sub.add_parser("feed-react", help="react to a feed unit")
    p.add_argument("unit"); p.add_argument("reaction", nargs="?", default="love")
    p.set_defaults(fn=cmd_feed_react)
    sub.add_parser("feed-prompt", help="show feed prompt").set_defaults(fn=cmd_feed_prompt)
    sub.add_parser("goals", help="list goals").set_defaults(fn=cmd_goals)
    p = sub.add_parser("goal", help="show one goal"); p.add_argument("id"); p.set_defaults(fn=cmd_goal)
    sub.add_parser("ideas", help="list idea cards").set_defaults(fn=cmd_ideas)
    p = sub.add_parser("idea", help="show one idea"); p.add_argument("id"); p.set_defaults(fn=cmd_idea)
    p = sub.add_parser("idea-exec", help="execute an idea (agent acts on it)")
    p.add_argument("id"); p.add_argument("--thread", default=None); p.set_defaults(fn=cmd_idea_exec)
    sub.add_parser("unread", help="unread counts").set_defaults(fn=cmd_unread)
    p = sub.add_parser("seen", help="mark a thread seen"); p.add_argument("thread")
    p.set_defaults(fn=cmd_seen)
    p = sub.add_parser("session-start", help="start a new side chat")
    p.add_argument("--title", default=None); p.set_defaults(fn=cmd_session_start)
    for kind, help_text in [("rename", "rename a session"), ("pin", "pin a session"),
                            ("unpin", "unpin a session"), ("archive", "archive a session"),
                            ("unarchive", "unarchive a session"), ("delete", "delete a session")]:
        p = sub.add_parser(f"session-{kind}", help=help_text)
        p.add_argument("id")
        if kind == "rename":
            p.add_argument("title")
        p.set_defaults(fn=cmd_session_op(kind))
    p = sub.add_parser("wake", help="wake a sleeping Muse VM and wait until it is ready")
    p.add_argument("--wait", type=float, default=60.0, help="seconds to wait for it to come up (1-120, default 60)")
    p.set_defaults(fn=cmd_wake)
    p = sub.add_parser("raw", help="call any gateway method (escape hatch)")
    p.add_argument("method"); p.add_argument("--body", default=None)
    p.add_argument("--param", action="append", default=[], help="path param k=v (repeatable)")
    p.add_argument("--timeout", type=int, default=30); p.set_defaults(fn=cmd_raw)

    args = ap.parse_args()
    from muse_mcp.client import VMNotReady, redact    # here: muse_mcp.client itself imports this module
    try:
        args.fn(args)
    except AuthError as e:
        print(f"auth error: {e}", file=sys.stderr)
        sys.exit(2)
    except accounts.AccountMismatch as e:
        print(f"account mismatch: {e}", file=sys.stderr)
        sys.exit(2)
    except VMNotReady as e:
        print(f"not ready: {e}", file=sys.stderr)
        sys.exit(5)
    except GatewayError as e:
        print(f"gateway error: {e}", file=sys.stderr)
        sys.exit(3)
    except TimeoutError as e:
        print(f"timeout: {e}", file=sys.stderr)
        sys.exit(4)
    except Exception as e:                                  # a connection problem should read as one line, not a traceback
        if os.environ.get("MUSE_DEBUG"):
            raise
        print(f"error: {type(e).__name__}: {redact(str(e))[:300]}  (set MUSE_DEBUG=1 to see the full trace)",
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

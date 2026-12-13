# SPDX-License-Identifier: GPL-2.0-only
"""A stand-in `owly` that speaks the JSON CLI, for tests and for the selftest.

It is a template: `FAKE.format(python=sys.executable)` gives a script that
logs every argv it saw and every answer it was given to `$FAKE_OWLY_LOG`, so a
test can assert on behaviour without a radio. `$FAKE_OWLY_MODE` selects the
failure modes (`radio-fails`, `send-fails`, `withdraw`).
"""

import textwrap

FAKE = textwrap.dedent('''\
    #!{python}
    import json, os, signal, sys, time

    LOG = os.environ["FAKE_OWLY_LOG"]
    MODE = os.environ.get("FAKE_OWLY_MODE", "ok")

    def log(kind, payload):
        with open(LOG, "a") as handle:
            handle.write(json.dumps({{"kind": kind, "payload": payload}}) + "\\n")

    def out(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    argv = sys.argv[1:]
    log("argv", argv)

    if argv[:2] == ["radio", "up"]:
        if MODE == "radio-fails":
            sys.stderr.write("cannot open awdl0: operation not permitted\\n")
            sys.exit(1)
        out({{"event": "ready"}})
        def bye(signum, frame):
            log("radio-signal", signum)
            sys.exit(0)
        signal.signal(signal.SIGINT, bye)
        signal.signal(signal.SIGTERM, bye)
        while True:
            time.sleep(0.05)

    if argv[:1] == ["browse"]:
        out({{"event": "receiver", "id": "aaaa1111", "name": "Jane's iPhone",
              "address": "[fe80::1%4]:8770"}})
        out({{"event": "receiver", "id": "bbbb2222", "name": "Kitchen iPad",
              "address": "[fe80::2%4]:8770"}})
        out({{"event": "receiver"}})          # no id: must be dropped
        sys.stdout.write("not json at all\\n")
        sys.stdout.flush()
        sys.exit(0)

    if argv[:1] == ["receive"]:
        signal.signal(signal.SIGINT, lambda signum, frame: sys.exit(0))
        folder = argv[argv.index("--dir") + 1]
        out({{"event": "ready"}})
        out({{"event": "request", "id": 7, "sender": "Jane's iPhone",
              "items": ["photo.jpg", "notes.txt"], "timeout": 15}})
        if MODE == "withdraw":
            out({{"event": "withdrawn", "id": 7}})
        for line in sys.stdin:
            try:
                answer = json.loads(line)
            except ValueError:
                continue
            log("answer", answer)
            if answer.get("accept"):
                out({{"event": "received", "id": answer.get("id"),
                      "paths": [os.path.join(folder, "photo.jpg")]}})
            else:
                out({{"event": "withdrawn", "id": answer.get("id")}})
        sys.exit(0)

    if argv[:1] == ["send"]:
        if MODE == "send-fails":
            sys.stderr.write("no receiver answered on awdl0\\n")
            sys.exit(1)
        log("sent", {{"to": argv[argv.index("--to") + 1],
                      "files": argv[argv.index("--") + 1:]}})
        sys.exit(0)

    sys.stderr.write("fake owly: unknown command %r\\n" % (argv,))
    sys.exit(2)
''')

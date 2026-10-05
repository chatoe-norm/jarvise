import json
import urllib.request

req = urllib.request.Request("http://127.0.0.1:8090/jobs/paper-auto-decide", method="POST")
with urllib.request.urlopen(req, timeout=120) as resp:
    print(resp.read().decode())

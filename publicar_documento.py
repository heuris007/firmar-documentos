#!/usr/bin/env python3
"""Publica un documento del panel Firma de Documentos en GitHub Pages.

Uso:
  publicar_documento.py EXPORT.json
    EXPORT.json = salida de la acción exportdocument del panel
    (id, token, title, signerName, spots, pdfBase64).
  publicar_documento.py --verificar TOKEN
    Solo verifica la URL pública de un documento ya publicado.

Escribe docs/<token>.json y docs/<token>.pdf en este repo, hace commit
y push, y verifica por HTTP la página, el JSON y el PDF públicos.
"""
import base64, json, subprocess, sys, time, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent
BASE = "https://heuris007.github.io/firmar-documentos/"
REGISTRO = REPO / "recibidos.json"  # local, no se publica: token -> buzón de recepción

def run(*args):
    print("+", " ".join(args)); subprocess.run(args, cwd=REPO, check=True)

def http_ok(url):
    out = subprocess.run(["curl","-s","-w","\n%{http_code}","--max-time","30",url],
                         capture_output=True, check=True).stdout
    body, _, code = out.rpartition(b"\n")
    return int(code), body

def verify(token):
    url = BASE + "#/firmar/" + token
    for intento in range(12):
        try:
            s1, html = http_ok(BASE)
            s2, js = http_ok(BASE + "docs/" + token + ".json")
            s3, pdf = http_ok(BASE + "docs/" + token + ".pdf")
            cfg = json.loads(js)
            ok = s1 == s2 == s3 == 200 and pdf[:4] == b"%PDF" and len(cfg.get("spots", [])) > 0
            print(f"HTTP página={s1} json={s2} pdf={s3} spots={len(cfg.get('spots',[]))} titulo={cfg.get('title')!r}")
            if ok:
                print("URL pública:", url); return url
        except Exception as e:
            print("esperando Pages…", e)
        time.sleep(10)
    raise SystemExit("La URL pública no verificó a tiempo: " + url)

def buzon_recepcion(token):
    """Buzón webhook.site único por documento: la página pública hace POST
    del PDF firmado ahí al confirmar y el agente lo recoge e importa al
    panel. El cliente solo firma; no descarga ni envía nada. El buzón
    expira a los 7 días; se renueva si le quedan menos de 2."""
    registro = {}
    if REGISTRO.exists():
        registro = json.loads(REGISTRO.read_text())
    actual = registro.get(token)
    if actual:
        expira = datetime.fromisoformat(actual["expiresAt"])
        if expira - datetime.now(timezone.utc) > timedelta(days=2):
            return actual["receiveUrl"], actual["receiveUuid"]
    body = json.dumps({"default_status": 200, "default_content": "ok",
                       "default_content_type": "text/plain", "cors": True}).encode()
    req = urllib.request.Request("https://webhook.site/token", data=body,
                                 headers={"Content-Type": "application/json"})
    creado = json.loads(urllib.request.urlopen(req, timeout=30).read())
    uuid = creado["uuid"]
    expira = datetime.now(timezone.utc) + timedelta(seconds=creado.get("expiry", 604799))
    registro[token] = {"receiveUuid": uuid,
                       "receiveUrl": f"https://webhook.site/{uuid}",
                       "expiresAt": expira.isoformat()}
    REGISTRO.write_text(json.dumps(registro, indent=1))
    print("Buzón de recepción creado, expira", expira.date())
    return registro[token]["receiveUrl"], uuid

def publish(export_path):
    data = json.loads(Path(export_path).read_text())
    d = data.get("data", data)
    token = d["token"]; spots = d["spots"]
    labels = d.get("spotLabels") or []
    receive_url, _uuid = buzon_recepcion(token)
    cfg = {"title": d.get("title", "Firmar documento"),
           "token": token,
           "signerName": d.get("signerName", ""),
           "receiveUrl": receive_url,
           "pdf": f"docs/{token}.pdf",
           "spots": [dict(page=s.get("page", 0), x=s["x"], y=s["y"], w=s["w"], h=s["h"],
                          **({"label": labels[i]} if i < len(labels) and labels[i] else {}))
                     for i, s in enumerate(spots)]}
    docs = REPO / "docs"; docs.mkdir(exist_ok=True)
    (docs / f"{token}.json").write_text(json.dumps(cfg, ensure_ascii=False))
    (docs / f"{token}.pdf").write_bytes(base64.b64decode(d["pdfBase64"]))
    run("git", "add", "index.html", f"docs/{token}.json", f"docs/{token}.pdf")
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=REPO).returncode:
        run("git", "-c", "user.name=Heuris", "-c", "user.email=heuristorres@gmail.com",
            "commit", "-m", f"Documento para firmar: {cfg['title']}")
        run("git", "push")
    else:
        print("Sin cambios que publicar.")
    return verify(token)

if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--verificar":
        verify(sys.argv[2])
    elif len(sys.argv) == 2:
        publish(sys.argv[1])
    else:
        raise SystemExit(__doc__)

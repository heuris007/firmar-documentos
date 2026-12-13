#!/usr/bin/env python3
"""Recoge documentos creados en el panel público de GitHub (panel.html).

El panel público genera un token corto y hace POST del documento a un
buzón de entrada webhook.site fijo (su uuid va en panel.html; es público).
Este script, corrido por el vigilante de cada minuto:
  1. Crea/renueva el buzón de entrada si falta o vence en <2 días
     (actualiza el uuid en panel.html, commit y push solo de panel.html).
  2. Lee los POST nuevos del buzón, valida cada payload (token hex de 32,
     título/cliente cortos, 1-20 lugares válidos, PDF <=5 MB que empieza
     con %PDF) e ignora todo lo demás (el buzón es público: puede llegar
     spam). Máximo 5 documentos nuevos por corrida.
  3. Publica cada documento válido con publicar_documento.publish(), que
     crea su buzón de recepción del firmado y escribe docs/<token>.json+pdf.
     Si el token ya está publicado, no lo sobrescribe.
  4. Revisa los buzones de recepción de documentos del panel público y
     guarda el firmado en firmados/<token>.pdf cuando llega uno nuevo.
     Además publica la marca de firmado docs/<token>.firmado.json
     {token, signerName, signedAt} y el PDF firmado
     docs/<token>-firmado.pdf, para que el panel público lo mueva solo
     de Pendientes a «Tus documentos» con Ver/Descargar firmado.

Registro local (nunca se publica): buzon-entrada.json
  {uuid, expiresAt, seenRequests[], panelTokens{token:{title,signedAt}}}
"""
import base64, hashlib, json, re, subprocess, sys, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent
REGISTRO = REPO / "buzon-entrada.json"
MAX_PDF = 5 * 1024 * 1024
MAX_NUEVOS = 5
TOKEN_RE = re.compile(r"^[a-f0-9]{32}$")


def run(*args):
    print("+", " ".join(args))
    subprocess.run(args, cwd=REPO, check=True)


def cargar():
    if REGISTRO.exists():
        return json.loads(REGISTRO.read_text())
    return {"uuid": None, "expiresAt": None, "seenRequests": [], "panelTokens": {}}


def guardar(reg):
    REGISTRO.write_text(json.dumps(reg, indent=1, ensure_ascii=False))


def crear_buzon():
    body = json.dumps({"default_status": 200, "default_content": "ok",
                       "default_content_type": "text/plain", "cors": True}).encode()
    req = urllib.request.Request("https://webhook.site/token", data=body,
                                 headers={"Content-Type": "application/json"})
    creado = json.loads(urllib.request.urlopen(req, timeout=30).read())
    expira = datetime.now(timezone.utc) + timedelta(seconds=creado.get("expiry", 604799))
    return creado["uuid"], expira


def asegurar_buzon(reg):
    """Crea/renueva el buzón de entrada y deja su uuid en panel.html."""
    vence = None
    if reg.get("expiresAt"):
        vence = datetime.fromisoformat(reg["expiresAt"])
    if reg.get("uuid") and vence and vence - datetime.now(timezone.utc) > timedelta(days=2):
        return reg
    uuid, expira = crear_buzon()
    reg["uuid"] = uuid
    reg["expiresAt"] = expira.isoformat()
    guardar(reg)
    cambiados = []
    for nombre in ("panel.html", "admin.html"):
        f = REPO / nombre
        if not f.exists():
            continue
        html = f.read_text()
        nuevo, n = re.subn(r'const INBOX_UUID="[^"]*";',
                           f'const INBOX_UUID="{uuid}";', html, count=1)
        if n and nuevo != html:
            f.write_text(nuevo)
            cambiados.append(nombre)
    if cambiados:
        run("git", "add", *cambiados)
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=REPO).returncode:
            run("git", "-c", "user.name=Heuris", "-c", "user.email=heuristorres@gmail.com",
                "commit", "-m", "Renovar buzon de entrada del panel")
            run("git", "push")
    print(f"Buzón de entrada listo, vence {expira.date()}")
    return reg


def leer_requests(uuid):
    url = f"https://webhook.site/token/{uuid}/requests?sorting=newest&per_page=50"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    data = json.loads(urllib.request.urlopen(req, timeout=30).read())
    return data.get("data", [])


def validar(payload):
    """Devuelve el export listo para publicar o None si no es válido."""
    if not isinstance(payload, dict) or payload.get("type") != "panel-doc":
        return None
    token = payload.get("token", "")
    title = str(payload.get("title", "")).strip()
    signer = str(payload.get("signerName", "")).strip()
    spots = payload.get("spots")
    if not TOKEN_RE.match(token) or not (1 <= len(title) <= 120) or not (1 <= len(signer) <= 120):
        return None
    if not isinstance(spots, list) or not (1 <= len(spots) <= 20):
        return None
    limpios = []
    for s in spots:
        try:
            page, x, y, w, h = int(s["page"]), float(s["x"]), float(s["y"]), float(s["w"]), float(s["h"])
        except Exception:
            return None
        if not (0 <= page <= 50 and 0 <= x <= 1 and 0 <= y <= 1 and 0 < w <= 1 and 0 < h <= 1
                and x + w <= 1.001 and y + h <= 1.001):
            return None
        limpios.append({"page": page, "x": x, "y": y, "w": w, "h": h})
    try:
        pdf = base64.b64decode(payload.get("pdfBase64", ""), validate=True)
    except Exception:
        return None
    if not (100 <= len(pdf) <= MAX_PDF) or not pdf.startswith(b"%PDF"):
        return None
    perfil = str(payload.get("profile", "")).strip()
    if perfil and not re.match(r"^[a-z0-9][a-z0-9-]{2,40}$", perfil):
        return None
    return {"token": token, "title": title, "signerName": signer,
            "spots": limpios, "pdfBase64": base64.b64encode(pdf).decode(),
            "profile": perfil,
            "_pdf_sha": hashlib.sha256(pdf).hexdigest()}


def procesar_perfil(payload):
    """Crea/actualiza/elimina un perfil publicado en perfiles/<id>.json.

    Solo el panel principal (admin.html) crea perfiles; el payload exige
    el código del administrador. Ojo honesto: el repo es público, así que
    el código de cada perfil queda en un archivo público y la puerta es
    en la página, no seguridad real de servidor.
    """
    if payload.get("adminCode") != "2407":
        print("perfil ignorado: sin código de administrador")
        return False
    action = payload.get("action")
    pid = str(payload.get("id", "")).strip()
    name = str(payload.get("name", "")).strip()
    code = str(payload.get("code", "")).strip()
    if action not in ("create", "update", "delete"):
        return False
    if not re.match(r"^[a-z0-9][a-z0-9-]{2,40}$", pid):
        return False
    destino = REPO / "perfiles" / f"{pid}.json"
    if action == "delete":
        if destino.exists():
            destino.unlink()
            run("git", "add", "-A", f"perfiles/{pid}.json")
            if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=REPO).returncode:
                run("git", "-c", "user.name=Heuris", "-c", "user.email=heuristorres@gmail.com",
                    "commit", "-m", f"Eliminar perfil {pid}")
                run("git", "push")
            print("PERFIL eliminado", pid)
        return True
    if not (2 <= len(name) <= 80) or not re.match(r"^[0-9]{4,8}$", code):
        print("perfil ignorado: nombre/código no válidos", pid)
        return False
    destino.parent.mkdir(exist_ok=True)
    destino.write_text(json.dumps(
        {"id": pid, "name": name, "code": code, "active": bool(payload.get("active", True))},
        ensure_ascii=False))
    run("git", "add", f"perfiles/{pid}.json")
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=REPO).returncode:
        run("git", "-c", "user.name=Heuris", "-c", "user.email=heuristorres@gmail.com",
            "commit", "-m", f"Perfil {name}")
        run("git", "push")
    print("PERFIL publicado", pid, name, "activo" if payload.get("active", True) else "desactivado")
    return True


def publicar_nuevos(reg):
    import publicar_documento
    seen = set(reg.get("seenRequests", []))
    publicados = []
    for r in leer_requests(reg["uuid"]):
        rid = r.get("uuid")
        if not rid or rid in seen:
            continue
        seen.add(rid)
        try:
            payload = json.loads(r.get("content") or "")
        except Exception:
            continue
        if isinstance(payload, dict) and payload.get("type") == "panel-profile":
            if procesar_perfil(payload):
                publicados.append((f"Perfil {payload.get('name','')}",
                                   "https://heuris007.github.io/firmar-documentos/panel.html?perfil=" + str(payload.get("id", ""))))
            continue
        exp = validar(payload)
        if not exp:
            print("ignorado payload no válido", rid)
            continue
        token = exp["token"]
        if (REPO / "docs" / f"{token}.json").exists():
            print("token ya publicado, no se sobrescribe", token)
            reg["panelTokens"].setdefault(token, {"title": exp["title"]})
            continue
        if len(publicados) >= MAX_NUEVOS:
            seen.discard(rid)  # queda para la próxima corrida
            continue
        tmp = REPO / f".export-{token}.json"
        tmp.write_text(json.dumps({k: v for k, v in exp.items() if not k.startswith("_")}))
        try:
            url = publicar_documento.publish(str(tmp))
        finally:
            tmp.unlink(missing_ok=True)
        reg["panelTokens"][token] = {"title": exp["title"], "signerName": exp["signerName"], "profile": exp.get("profile", "")}
        publicados.append((exp["title"], url))
        print("PUBLICADO", exp["title"], url)
    reg["seenRequests"] = sorted(seen)[-500:]
    return publicados


def publicar_marca_firmado(token, signer, signed_at, pdf):
    """Publica marca + PDF firmado para que el panel se entere solo.

    Sin teléfono/correo/código: solo token, quién firmó y cuándo, igual
    que el documento ya publicado en docs/<token>.json.
    """
    docs = REPO / "docs"
    docs.mkdir(exist_ok=True)
    marca = {"token": token, "signerName": signer, "signedAt": signed_at,
             "signedPdf": f"docs/{token}-firmado.pdf"}
    (docs / f"{token}.firmado.json").write_text(
        json.dumps(marca, ensure_ascii=False))
    (docs / f"{token}-firmado.pdf").write_bytes(pdf)
    run("git", "add", f"docs/{token}.firmado.json", f"docs/{token}-firmado.pdf")
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=REPO).returncode:
        run("git", "-c", "user.name=Heuris", "-c", "user.email=heuristorres@gmail.com",
            "commit", "-m", f"Firmado: {token}")
        run("git", "push")
        print("MARCA DE FIRMADO publicada", token)
    else:
        print("marca de firmado ya publicada", token)


def recoger_firmados(reg):
    """Guarda el firmado y publica su marca para el panel público."""
    recibidos_path = REPO / "recibidos.json"
    recibidos = json.loads(recibidos_path.read_text()) if recibidos_path.exists() else {}
    nuevos = []
    for token, info in list(reg.get("panelTokens", {}).items()):
        buzon = recibidos.get(token)
        if not buzon:
            continue
        try:
            reqs = leer_requests(buzon["receiveUuid"])
        except Exception as e:
            print("sin lectura de buzón", token, e)
            continue
        for r in reqs:  # newest first
            try:
                payload = json.loads(r.get("content") or "")
            except Exception:
                continue
            if payload.get("token") != token or not payload.get("signedPdfBase64"):
                continue
            marca = r.get("uuid")
            if info.get("signedRequest") == marca:
                # Ya recogido: si falta la marca pública, publícala ahora.
                local = REPO / "firmados" / f"{token}.pdf"
                if local.exists() and not (REPO / "docs" / f"{token}.firmado.json").exists():
                    signer = payload.get("signerName", "") or info.get("signerName", "")
                    info["signedBy"] = signer
                    publicar_marca_firmado(token, signer,
                                           info.get("signedAt") or datetime.now(timezone.utc).isoformat(),
                                           local.read_bytes())
                    nuevos.append((info.get("title", token), signer, token))
                break
            try:
                pdf = base64.b64decode(payload["signedPdfBase64"], validate=True)
            except Exception:
                continue
            if not pdf.startswith(b"%PDF") or len(pdf) > MAX_PDF * 2:
                continue
            destino = REPO / "firmados"
            destino.mkdir(exist_ok=True)
            (destino / f"{token}.pdf").write_bytes(pdf)
            info["signedRequest"] = marca
            info["signedAt"] = datetime.now(timezone.utc).isoformat()
            info["signedBy"] = payload.get("signerName", "") or info.get("signerName", "")
            publicar_marca_firmado(token, info["signedBy"], info["signedAt"], pdf)
            nuevos.append((info.get("title", token), payload.get("signerName", ""), token))
            print("FIRMADO recogido", info.get("title"), "por", payload.get("signerName"))
            break
        else:
            # Retroactivo: firmado recogido antes de existir la marca
            # (p. ej. «F» de Ramon) o marca que faltó publicar.
            local = REPO / "firmados" / f"{token}.pdf"
            marca_path = REPO / "docs" / f"{token}.firmado.json"
            if info.get("signedAt") and local.exists() and not marca_path.exists():
                publicar_marca_firmado(
                    token,
                    info.get("signedBy") or info.get("signerName", ""),
                    info["signedAt"], local.read_bytes())
                nuevos.append((info.get("title", token),
                               info.get("signedBy") or info.get("signerName", ""), token))
                print("MARCA retroactiva", info.get("title"), token)
    return nuevos


if __name__ == "__main__":
    reg = asegurar_buzon(cargar())
    if "--solo-buzon" in sys.argv:
        print(reg["uuid"], reg["expiresAt"])
        raise SystemExit(0)
    publicados = publicar_nuevos(reg)
    firmados = recoger_firmados(reg)
    guardar(reg)
    print(json.dumps({"publicados": publicados, "firmados": firmados,
                      "buzonVence": reg["expiresAt"]}, ensure_ascii=False))

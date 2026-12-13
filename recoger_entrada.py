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

Cobro por documento firmado (decisión de Heuris: US$1 por documento):
  Cada documento firmado de un perfil cuenta una sola vez (por token;
  firmar de nuevo el mismo documento no duplica). El vigilante publica
  perfiles/<id>.cobros.json {pendingCount, pendingAmountUsd, pending[],
  history[]} reconstruido desde panelTokens firmados con perfil menos
  los tokens ya cobrados del historial, así que es idempotente. El panel
  principal marca cobrado con un payload type=panel-cobro por el buzón
  de entrada y el vigilante mueve esos tokens al historial. Solo el
  administrador ve cobros; el panel del perfil no muestra precios.
  Firmados sin perfil registrado (anteriores) no se cuentan a nadie.
"""
import base64, hashlib, json, re, subprocess, sys, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent
REGISTRO = REPO / "buzon-entrada.json"
MAX_PDF = 5 * 1024 * 1024
MAX_NUEVOS = 5
TOKEN_RE = re.compile(r"^[a-f0-9]{32}$")
PRECIO_USD = 1  # US$1 por documento firmado, decisión de Heuris
GRATIS = 10  # primeros 10 documentos firmados gratis por perfil, decisión de Heuris 2026-12-13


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
    # La lectura con urllib se corta (IncompleteRead) con payloads grandes
    # por el proxy; curl --compressed sí trae la respuesta completa.
    ultimo = None
    for per_page in (20, 10, 5):
        url = f"https://webhook.site/token/{uuid}/requests?sorting=newest&per_page={per_page}"
        try:
            r = subprocess.run(
                ["curl", "-s", "--fail", "--http1.1", "--compressed",
                 "-H", "Accept: application/json", url],
                capture_output=True, timeout=90)
            if r.returncode != 0:
                raise RuntimeError(f"curl {r.returncode}")
            return json.loads(r.stdout).get("data", [])
        except Exception as e:
            ultimo = e
    raise ultimo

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


def _commit_push(archivos, mensaje):
    run("git", "add", "-A", *archivos)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=REPO).returncode:
        run("git", "-c", "user.name=Heuris", "-c", "user.email=heuristorres@gmail.com",
            "commit", "-m", mensaje)
        run("git", "push")
        return True
    return False


def _leer_cobros(pid):
    f = REPO / "perfiles" / f"{pid}.cobros.json"
    if f.exists():
        try:
            d = json.loads(f.read_text())
            if isinstance(d, dict):
                d.setdefault("history", [])
                return d
        except Exception:
            pass
    return {"id": pid, "history": []}


def _firmados_de_perfil(reg, pid):
    """Documentos firmados con ese perfil, uno por token, por fecha."""
    items = []
    for token, info in reg.get("panelTokens", {}).items():
        if info.get("profile") == pid and info.get("signedAt"):
            items.append({"token": token, "title": info.get("title", token),
                          "signedBy": info.get("signedBy") or info.get("signerName", ""),
                          "signedAt": info["signedAt"]})
    return sorted(items, key=lambda i: i["signedAt"])


def _pendientes_cobrables(reg, pid, cobrados):
    """Firmados que se cobran: del 11 en adelante (primeros 10 gratis),
    sin los ya marcados como cobrados."""
    return [i for i in _firmados_de_perfil(reg, pid)[GRATIS:]
            if i["token"] not in cobrados]


def sincronizar_cobros(reg, solo=None):
    """Publica perfiles/<id>.cobros.json al día para cada perfil.

    Pendiente = firmados del perfil cuyo token no está en el historial
    de cobros. Reconstruir desde panelTokens hace el conteo idempotente:
    recoger/firmar de nuevo el mismo documento nunca duplica.
    """
    perfiles_dir = REPO / "perfiles"
    if not perfiles_dir.exists():
        return []
    cambiados = []
    for f in sorted(perfiles_dir.glob("*.json")):
        if f.name.endswith(".cobros.json"):
            continue
        pid = f.stem
        if solo and pid != solo:
            continue
        actual = _leer_cobros(pid)
        cobrados = {i.get("token") for h in actual.get("history", [])
                    for i in h.get("items", [])}
        firmados = _firmados_de_perfil(reg, pid)
        pendientes = _pendientes_cobrables(reg, pid, cobrados)
        resumen = {"id": pid, "priceUsd": PRECIO_USD,
                   "freeTotal": GRATIS, "freeUsed": min(len(firmados), GRATIS),
                   "totalSigned": len(firmados),
                   "pendingCount": len(pendientes),
                   "pendingAmountUsd": len(pendientes) * PRECIO_USD,
                   "pending": pendientes,
                   "history": actual.get("history", [])}
        destino = perfiles_dir / f"{pid}.cobros.json"
        texto = json.dumps(resumen, ensure_ascii=False, indent=1)
        if not destino.exists() or destino.read_text() != texto:
            destino.write_text(texto)
            cambiados.append(f"perfiles/{pid}.cobros.json")
            print("COBROS", pid, "firmados pendientes", len(pendientes),
                  "US$", resumen["pendingAmountUsd"])
    if cambiados:
        _commit_push(cambiados, "Cobros por documento firmado")
    return cambiados


def procesar_cobro(payload, reg):
    """«Marcar como cobrado» del panel principal: mueve al historial los
    tokens que el administrador vio pendientes (o todos los pendientes
    si no vienen tokens). Repetirlo no duplica: ya cobrados no cuentan."""
    if payload.get("adminCode") != "2407":
        print("cobro ignorado: sin código de administrador")
        return False
    pid = str(payload.get("id", "")).strip()
    if not re.match(r"^[a-z0-9][a-z0-9-]{2,40}$", pid):
        return False
    if not (REPO / "perfiles" / f"{pid}.json").exists():
        print("cobro ignorado: perfil no existe", pid)
        return False
    actual = _leer_cobros(pid)
    cobrados = {i.get("token") for h in actual.get("history", [])
                for i in h.get("items", [])}
    pendientes = _pendientes_cobrables(reg, pid, cobrados)
    pedidos = payload.get("tokens")
    if isinstance(pedidos, list) and pedidos:
        pedidos = {t for t in pedidos if isinstance(t, str)}
        pendientes = [i for i in pendientes if i["token"] in pedidos]
    if not pendientes:
        print("cobro sin pendientes", pid)
        sincronizar_cobros(reg, solo=pid)
        return True
    actual.setdefault("history", []).append({
        "chargedAt": datetime.now(timezone.utc).isoformat(),
        "count": len(pendientes),
        "amountUsd": len(pendientes) * PRECIO_USD,
        "items": pendientes})
    destino = REPO / "perfiles" / f"{pid}.cobros.json"
    destino.write_text(json.dumps(
        {"id": pid, "priceUsd": PRECIO_USD, "pendingCount": 0,
         "pendingAmountUsd": 0, "pending": [], "history": actual["history"]},
        ensure_ascii=False, indent=1))
    _commit_push([f"perfiles/{pid}.cobros.json"], f"Cobrado {pid}")
    print("COBRADO", pid, len(pendientes), "documentos US$",
          len(pendientes) * PRECIO_USD)
    sincronizar_cobros(reg, solo=pid)
    return True


RESERVADOS = {"docs", "perfiles", "panel", "admin", "index", "firmados"}

def _alias_perfil(pid, name, destino):
    """Enlace corto del perfil: <alias>/ redirige a panel.html?perfil=<id>.
    Alias desde el nombre (VM TAX SERVICE CORP -> vm-tax), sin chocar con
    carpetas del sistema ni con el alias de otro perfil."""
    if destino.exists():
        try:
            previo = json.loads(destino.read_text()).get("alias", "")
            if previo and re.match(r"^[a-z0-9][a-z0-9-]{1,30}$", previo):
                return previo
        except Exception:
            pass
    import unicodedata
    limpio = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    palabras = [w for w in re.split(r"[^a-z0-9]+", limpio)
                if w and w not in ("corp", "srl", "inc", "llc", "the")]
    base = "-".join(palabras[:3])[:30].strip("-") or pid[:12]
    alias, n = base, 2
    while alias in RESERVADOS or (
            (REPO / alias / "index.html").exists()
            and pid not in (REPO / alias / "index.html").read_text()):
        alias = f"{base}-{n}"; n += 1
    return alias

def _escribir_alias(alias, pid, name):
    d = REPO / alias; d.mkdir(exist_ok=True)
    (d / "index.html").write_text(
        "<!DOCTYPE html><html lang=\"es\"><head><meta charset=\"utf-8\">"
        f"<title>{name} · HST Signs Document</title>"
        f"<meta http-equiv=\"refresh\" content=\"0;url=../panel.html?perfil={pid}\">"
        "</head><body><script>"
        f"location.replace('../panel.html?perfil={pid}');"
        "</script></body></html>\n")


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
        cobros = REPO / "perfiles" / f"{pid}.cobros.json"
        alias_previo = ""
        if destino.exists():
            try: alias_previo = json.loads(destino.read_text()).get("alias", "")
            except Exception: pass
        if destino.exists() or cobros.exists():
            destino.unlink(missing_ok=True)
            cobros.unlink(missing_ok=True)
            rutas = [f"perfiles/{pid}.json", f"perfiles/{pid}.cobros.json"]
            if alias_previo and re.match(r"^[a-z0-9][a-z0-9-]{1,30}$", alias_previo):
                (REPO / alias_previo / "index.html").unlink(missing_ok=True)
                rutas.append(f"{alias_previo}/index.html")
            run("git", "add", "-A", *rutas)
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
    alias = _alias_perfil(pid, name, destino)
    _escribir_alias(alias, pid, name)
    destino.write_text(json.dumps(
        {"id": pid, "name": name, "code": code,
         "active": bool(payload.get("active", True)), "alias": alias},
        ensure_ascii=False))
    run("git", "add", f"perfiles/{pid}.json", f"{alias}/index.html")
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
        if isinstance(payload, dict) and payload.get("type") == "panel-cobro":
            procesar_cobro(payload, reg)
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


def publicar_marca_firmado(token, signer, signed_at, pdf, profile=""):
    """Publica marca + PDF firmado para que el panel se entere solo.

    Sin teléfono/correo/código: solo token, quién firmó, cuándo y a qué
    perfil pertenece el documento (para el cobro por firmado), igual que
    el documento ya publicado en docs/<token>.json.
    """
    docs = REPO / "docs"
    docs.mkdir(exist_ok=True)
    marca = {"token": token, "signerName": signer, "signedAt": signed_at,
             "profile": profile or "",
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
                                           local.read_bytes(), info.get("profile", ""))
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
            publicar_marca_firmado(token, info["signedBy"], info["signedAt"], pdf, info.get("profile", ""))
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
                    info["signedAt"], local.read_bytes(), info.get("profile", ""))
                nuevos.append((info.get("title", token),
                               info.get("signedBy") or info.get("signerName", ""), token))
                print("MARCA retroactiva", info.get("title"), token)
    return nuevos


def completar_marcas_perfil(reg):
    """Retroactivo: marcas de firmado publicadas antes del cobro no traen
    perfil; si el registro local lo conoce, se añade a la marca."""
    cambiados = []
    for token, info in reg.get("panelTokens", {}).items():
        perfil = info.get("profile", "")
        marca_path = REPO / "docs" / f"{token}.firmado.json"
        if not perfil or not marca_path.exists():
            continue
        try:
            marca = json.loads(marca_path.read_text())
        except Exception:
            continue
        if marca.get("profile") != perfil:
            marca["profile"] = perfil
            marca_path.write_text(json.dumps(marca, ensure_ascii=False))
            cambiados.append(f"docs/{token}.firmado.json")
    if cambiados:
        _commit_push(cambiados, "Perfil en marca de firmado")
    return cambiados


if __name__ == "__main__":
    reg = asegurar_buzon(cargar())
    if "--solo-buzon" in sys.argv:
        print(reg["uuid"], reg["expiresAt"])
        raise SystemExit(0)
    publicados = publicar_nuevos(reg)
    firmados = recoger_firmados(reg)
    completar_marcas_perfil(reg)
    sincronizar_cobros(reg)
    guardar(reg)
    print(json.dumps({"publicados": publicados, "firmados": firmados,
                      "buzonVence": reg["expiresAt"]}, ensure_ascii=False))

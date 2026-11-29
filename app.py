from flask import (Flask, render_template, request, redirect, url_for, session,
                   flash, abort, Response)
from werkzeug.middleware.proxy_fix import ProxyFix
from functools import wraps
import base64
import hashlib
import hmac
import os
import random
import re
import secrets
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone, time as time_

# ====== FIREBASE ======
import firebase_admin
from firebase_admin import credentials, db

import ideas
from iconos import icono

app = Flask(__name__)
# El repo es público: en Render define SECRET_KEY como variable de entorno.
app.secret_key = os.environ.get("SECRET_KEY", "intercambio_ultra_secreto_2025")
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # 8 MB por envío
app.jinja_env.globals["icono"] = icono
# Render pone la app detrás de un proxy; así los enlaces salen con https.
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

# Contraseña del panel del organizador (/admin). Se define como variable de entorno.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

# -----------------------
#  INICIALIZAR FIREBASE
# -----------------------
# OPCIÓN 1 (LOCAL): archivo firebase_key.json en la raíz del proyecto
# OPCIÓN 2 (Render u otro): usar variable de entorno con ruta al JSON
# Ej: export GOOGLE_APPLICATION_CREDENTIALS=/etc/secrets/firebase_key.json
cred_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "firebase_key.json")
cred = credentials.Certificate(cred_path)

firebase_admin.initialize_app(cred, {
    "databaseURL": "https://intercambio-amigo-secreto-default-rtdb.firebaseio.com/"
})


# ======================
#  CONFIGURACIÓN DE GRUPOS
# ======================
# Estructura en Firebase:
# grupos/
#   {CODIGO}/
#     nombre: "Familia"
#     estado: "abierto" | "sorteado"
#     fecha: "2026-12-24"        (opcional, día del intercambio)
#     presupuesto_min / presupuesto_max: pesos (por defecto 200 y 500)
#     creado: timestamp
#     participantes/{clave}: {nombre: "Tía Carla", registrado: timestamp}
#     wishlists/{clave}: ["regalo 1", "regalo 2", "regalo 3"]
#     notas/{clave}: "talla M, color negro, link..."   (opcional)
#     asignaciones/{clave}: clave_del_amigo_secreto
#     vistos/{clave}: true   (ya abrió "¿Quién me tocó?")

MIN_PARTICIPANTES = 3
LARGO_CODIGO = 6
# Sin 0/O ni 1/I/L para que no se confundan al copiarlo a mano
ALFABETO_CODIGO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
LARGO_MAX_NOMBRE = 40
LARGO_MAX_NOTA = 200
MAX_DESEOS = 10
MIN_DESEOS = 3
MAX_FALLOS_PIN = 5          # intentos fallidos antes de bloquear
BLOQUEO_PIN_SEG = 10 * 60   # minutos de bloqueo tras demasiados fallos
PRESUPUESTO_MIN_DEFECTO = 200
PRESUPUESTO_MAX_DEFECTO = 500


class ErrorGrupo(Exception):
    """Error con un mensaje que se le puede mostrar al usuario."""


# ======================
#  FUNCIONES DE AYUDA
# ======================

def normalizar_codigo(texto) -> str:
    """'abc-123 ' -> 'ABC123'"""
    return re.sub(r"[^A-Z0-9]", "", (texto or "").upper())


def limpiar_nombre(texto) -> str:
    """Quita espacios de más y limita el largo."""
    return " ".join((texto or "").split())[:LARGO_MAX_NOMBRE]


def clave_de_nombre(nombre: str) -> str:
    """Convierte un nombre en una clave segura para Firebase.

    'José Luis' y 'jose  luis' dan la misma clave, así la persona puede
    volver a entrar aunque no escriba exactamente igual los acentos o mayúsculas.
    """
    texto = unicodedata.normalize("NFKD", nombre)
    texto = "".join(c for c in texto if not unicodedata.combining(c)).lower()
    texto = re.sub(r"[^a-z0-9]+", "_", texto).strip("_")
    if texto.isdigit():
        # Firebase convierte en lista los nodos con claves numéricas
        texto = "n" + texto
    return texto


def ref_grupo(codigo: str, *partes):
    return db.reference("/".join(["grupos", codigo, *partes]))


def obtener_grupo(codigo: str):
    """Devuelve el dict del grupo o None si no existe."""
    if not codigo:
        return None
    data = ref_grupo(codigo).get()
    return data if isinstance(data, dict) else None


def listar_grupos() -> dict:
    data = db.reference("grupos").get()
    return data if isinstance(data, dict) else {}


def _subdict(grupo, llave) -> dict:
    data = (grupo or {}).get(llave)
    return data if isinstance(data, dict) else {}


def participantes_de(grupo) -> dict:
    return _subdict(grupo, "participantes")


def nombre_de(grupo, clave: str) -> str:
    """Nombre tal como la persona lo escribió al registrarse."""
    p = participantes_de(grupo).get(clave)
    if isinstance(p, dict) and p.get("nombre"):
        return p["nombre"]
    return clave


def _hoy() -> date:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Mexico_City")).date()
    except Exception:  # sin base de zonas horarias: UTC-6 fijo
        return datetime.now(timezone(timedelta(hours=-6))).date()


def _ahora() -> datetime:
    """Hora actual (con zona) en Ciudad del Carmen / CDMX."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Mexico_City"))
    except Exception:  # sin base de zonas horarias: UTC-6 fijo
        return datetime.now(timezone(timedelta(hours=-6)))


def _entero(valor, defecto):
    try:
        return int(valor)
    except (TypeError, ValueError):
        return defecto


def presupuesto_de(grupo):
    """(mínimo, máximo) en pesos."""
    minimo = _entero((grupo or {}).get("presupuesto_min"), PRESUPUESTO_MIN_DEFECTO)
    maximo = _entero((grupo or {}).get("presupuesto_max"), PRESUPUESTO_MAX_DEFECTO)
    return minimo, maximo


MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


FECHA_DEFECTO = "2026-12-20"
HORA_DEFECTO = "20:00"


def _hora_texto(h: int, m: int) -> str:
    sufijo = "am" if h < 12 else "pm"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {sufijo}"


def info_fecha(grupo):
    """Devuelve None o {texto, mensaje, objetivo_ms, pasado} para la cuenta regresiva.

    Si el grupo nunca configuró fecha se usa la de por defecto; una fecha
    guardada como vacía significa "sin cuenta regresiva".
    """
    grupo = grupo or {}
    crudo = grupo.get("fecha", FECHA_DEFECTO)
    try:
        f = date.fromisoformat(crudo or "")
        hh, mm = (int(x) for x in (grupo.get("hora") or HORA_DEFECTO).split(":"))
        objetivo = datetime(f.year, f.month, f.day, hh, mm,
                            tzinfo=_ahora().tzinfo)
    except (ValueError, TypeError):
        return None
    falta = int((objetivo - _ahora()).total_seconds())
    texto = f"{f.day} de {MESES[f.month - 1]}, {_hora_texto(hh, mm)}"
    if falta <= 0:
        pasado = (-falta) > 6 * 3600
        mensaje = "El intercambio ya pasó" if pasado else "¡Ya es hora!"
    else:
        pasado = False
        dias, resto = divmod(falta, 86400)
        horas, resto = divmod(resto, 3600)
        minutos = resto // 60
        if dias:
            mensaje = f"Faltan {dias} día{'s' if dias != 1 else ''} y {horas} h"
        else:
            mensaje = f"Faltan {horas} h {minutos} min"
    return {
        "texto": texto,
        "mensaje": mensaje,
        "objetivo_ms": int(objetivo.timestamp() * 1000),
        "pasado": pasado,
    }


def guardar_config(codigo: str, fecha: str, hora: str, minimo, maximo):
    """Guarda fecha, hora y presupuesto del grupo; lanza ErrorGrupo si algo no cuadra."""
    fecha = (fecha or "").strip()
    hora = (hora or "").strip() or HORA_DEFECTO
    if fecha:
        try:
            date.fromisoformat(fecha)
        except ValueError:
            raise ErrorGrupo("La fecha no es válida.")
        try:
            hh, mm = (int(x) for x in hora.split(":"))
            time_(hh, mm)
        except (ValueError, TypeError):
            raise ErrorGrupo("La hora no es válida.")
        hora = f"{hh:02d}:{mm:02d}"
    try:
        minimo, maximo = int(minimo), int(maximo)
    except (TypeError, ValueError):
        raise ErrorGrupo("El presupuesto debe ser un número.")
    if not (0 <= minimo <= maximo <= 100000):
        raise ErrorGrupo("El presupuesto mínimo debe ser menor o igual al máximo.")
    ref = ref_grupo(codigo)
    if ref.get() is None:
        raise ErrorGrupo("Ese grupo ya no existe.")
    ref_grupo(codigo, "presupuesto_min").set(minimo)
    ref_grupo(codigo, "presupuesto_max").set(maximo)
    if fecha:
        ref_grupo(codigo, "fecha").set(fecha)
        ref_grupo(codigo, "hora").set(hora)
    else:
        ref_grupo(codigo, "fecha").set("")  # vacío = sin cuenta regresiva
        ref_grupo(codigo, "hora").delete()


def crear_grupo(nombre: str) -> str:
    """Crea un grupo nuevo y devuelve su código."""
    for _ in range(20):
        codigo = "".join(secrets.choice(ALFABETO_CODIGO) for _ in range(LARGO_CODIGO))
        if ref_grupo(codigo).get() is None:
            ref_grupo(codigo).set({
                "nombre": nombre,
                "estado": "abierto",
                "creado": int(time.time()),
                "presupuesto_min": PRESUPUESTO_MIN_DEFECTO,
                "presupuesto_max": PRESUPUESTO_MAX_DEFECTO,
            })
            return codigo
    raise ErrorGrupo("No se pudo generar un código. Intenta de nuevo.")


def _hash_pin(pin: str, sal: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), sal.encode(), 100_000).hex()


def _datos_pin(pin: str) -> dict:
    sal = secrets.token_hex(8)
    return {"pin_sal": sal, "pin_hash": _hash_pin(pin, sal)}


def _pin_correcto(persona: dict, pin: str) -> bool:
    return hmac.compare_digest(
        _hash_pin(pin, persona.get("pin_sal", "")), persona.get("pin_hash", "")
    )


def entrar_o_registrar(codigo: str, nombre: str, pin: str = "") -> str:
    """Devuelve la clave del participante.

    Si el nombre ya está en el grupo, solo entra. Si es nuevo y el grupo
    sigue abierto, lo registra.
    """
    clave = clave_de_nombre(nombre)
    if not clave:
        raise ErrorGrupo("Escribe un nombre que tenga letras o números.")
    if not re.fullmatch(r"\d{4}", pin or ""):
        raise ErrorGrupo("Escribe un PIN de 4 números. Invéntalo tú: lo usarás para volver a entrar.")

    grupo = obtener_grupo(codigo)
    if grupo is None:
        raise ErrorGrupo("Ese código no existe. Revísalo e intenta de nuevo.")

    persona = participantes_de(grupo).get(clave)
    if isinstance(persona, dict):
        _verificar_pin(codigo, clave, persona, pin)
        return clave

    def _registrar(actual):
        # Transacción: evita registrar a alguien justo cuando se hace el sorteo
        if not isinstance(actual, dict):
            raise ErrorGrupo("Ese código no existe. Revísalo e intenta de nuevo.")
        if clave in participantes_de(actual):
            return actual
        if actual.get("estado") != "abierto":
            raise ErrorGrupo(
                f"El sorteo de «{actual.get('nombre', 'este grupo')}» ya se hizo, "
                "así que ya no se pueden unir personas nuevas. Si ya estabas "
                "registrado, escribe tu nombre igual que la primera vez."
            )
        actual.setdefault("participantes", {})
        if not isinstance(actual["participantes"], dict):
            actual["participantes"] = {}
        actual["participantes"][clave] = {
            "nombre": nombre,
            "registrado": int(time.time()),
            **_datos_pin(pin),
        }
        return actual

    ref_grupo(codigo).transaction(_registrar)
    return clave


def _verificar_pin(codigo: str, clave: str, persona: dict, pin: str):
    """Deja pasar solo con el PIN correcto; bloquea tras varios fallos."""
    ahora = int(time.time())
    bloqueo = _entero(persona.get("bloqueo"), 0)
    if bloqueo > ahora:
        minutos = (bloqueo - ahora) // 60 + 1
        raise ErrorGrupo(
            f"Demasiados intentos con ese nombre. Espera {minutos} min e intenta de nuevo."
        )

    ref = ref_grupo(codigo, "participantes", clave)
    if not persona.get("pin_hash"):
        # Persona registrada antes de que existieran los PIN: elige el suyo ahora
        ref.update(_datos_pin(pin))
        return

    if _pin_correcto(persona, pin):
        if persona.get("fallos"):
            ref.update({"fallos": None, "bloqueo": None})
        return

    fallos = _entero(persona.get("fallos"), 0) + 1
    if fallos >= MAX_FALLOS_PIN:
        ref.update({"fallos": None, "bloqueo": ahora + BLOQUEO_PIN_SEG})
        raise ErrorGrupo(
            "PIN incorrecto demasiadas veces. Por seguridad ese nombre queda "
            f"bloqueado {BLOQUEO_PIN_SEG // 60} minutos."
        )
    ref.update({"fallos": fallos})
    raise ErrorGrupo(
        "Ese nombre ya está registrado con otro PIN. Si eres tú, revisa tu PIN "
        f"(te quedan {MAX_FALLOS_PIN - fallos} intentos). Si no, usa otro nombre."
    )


def obtener_wishlist(codigo: str, clave: str):
    data = ref_grupo(codigo, "wishlists", clave).get()
    return list(data) if isinstance(data, list) else []


def guardar_wishlist(codigo: str, clave: str, lista):
    ref_grupo(codigo, "wishlists", clave).set(lista)


# ======================
#  FOTOS DE REFERENCIA
# ======================
LARGO_MAX_FOTO = 450 * 1024  # bytes por foto (el navegador ya las comprime)


def tipo_imagen(datos: bytes):
    """Mime según los primeros bytes (nunca confiamos en el nombre ni en SVG)."""
    if datos[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if datos[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if datos[:4] == b"RIFF" and datos[8:12] == b"WEBP":
        return "image/webp"
    return None


def ref_fotos(codigo: str, *partes):
    # Fuera de grupos/{codigo} para no cargar las fotos en cada petición
    return db.reference("/".join(["fotos", codigo, *partes]))


def fotos_de(grupo, clave) -> set:
    """Posiciones (1-based) que tienen foto; el índice vive en el grupo."""
    crudo = _subdict(grupo, "foto_idx").get(clave) or ""
    return {int(x) for x in str(crudo).split(",") if x.strip().isdigit()}


def guardar_fotos(codigo: str, clave: str, fotos: dict):
    """fotos: {posicion: (mime, bytes)} → reemplaza todas las fotos de la persona."""
    if fotos:
        ref_fotos(codigo, clave).set({
            f"f{i}": {"m": m, "d": base64.b64encode(b).decode()}
            for i, (m, b) in fotos.items()
        })
        ref_grupo(codigo, "foto_idx", clave).set(",".join(str(i) for i in sorted(fotos)))
    else:
        ref_fotos(codigo, clave).delete()
        ref_grupo(codigo, "foto_idx", clave).delete()


def leer_fotos(codigo: str, clave: str) -> dict:
    crudo = ref_fotos(codigo, clave).get() or {}
    salida = {}
    for llave, v in crudo.items():
        try:
            salida[int(llave[1:])] = (v["m"], base64.b64decode(v["d"]))
        except (KeyError, ValueError, TypeError):
            continue
    return salida


def obtener_nota(codigo: str, clave: str) -> str:
    data = ref_grupo(codigo, "notas", clave).get()
    return data if isinstance(data, str) else ""


def guardar_nota(codigo: str, clave: str, nota: str):
    nota = " ".join((nota or "").split())[:LARGO_MAX_NOTA]
    if nota:
        ref_grupo(codigo, "notas", clave).set(nota)
    else:
        ref_grupo(codigo, "notas", clave).delete()


def contexto_grupo(grupo) -> dict:
    """Datos del grupo que usan varias páginas (presupuesto y cuenta regresiva)."""
    minimo, maximo = presupuesto_de(grupo)
    return {
        "grupo_nombre": (grupo or {}).get("nombre", ""),
        "pmin": minimo,
        "pmax": maximo,
        "fecha": info_fecha(grupo),
    }


def sortear_grupo(codigo: str):
    """Hace el sorteo de todo el grupo de una vez.

    Se acomoda a todos en un círculo al azar y cada quien le regala al
    siguiente: nadie se saca a sí mismo y nadie se queda sin amigo secreto.
    """
    def _sortear(grupo):
        if not isinstance(grupo, dict):
            raise ErrorGrupo("Ese grupo ya no existe.")
        if grupo.get("estado") == "sorteado":
            raise ErrorGrupo("Ese grupo ya tiene sorteo.")
        claves = list(participantes_de(grupo).keys())
        if len(claves) < MIN_PARTICIPANTES:
            raise ErrorGrupo(
                f"Se necesitan al menos {MIN_PARTICIPANTES} personas para hacer el sorteo."
            )
        random.SystemRandom().shuffle(claves)
        grupo["asignaciones"] = {
            claves[i]: claves[(i + 1) % len(claves)] for i in range(len(claves))
        }
        grupo["vistos"] = None
        grupo["estado"] = "sorteado"
        return grupo

    ref_grupo(codigo).transaction(_sortear)


def reabrir_grupo(codigo: str):
    """Borra el sorteo y vuelve a abrir el registro."""
    ref_grupo(codigo, "asignaciones").delete()
    ref_grupo(codigo, "vistos").delete()
    ref_grupo(codigo, "intercambio").delete()
    ref_grupo(codigo, "estado").set("abierto")


def usuario_actual():
    """Devuelve (codigo, clave, grupo) del usuario en sesión, o None."""
    codigo = session.get("codigo")
    clave = session.get("usuario")
    if not codigo or not clave:
        return None
    grupo = obtener_grupo(codigo)
    if grupo is None or clave not in participantes_de(grupo):
        # El grupo o la persona se eliminaron
        session.pop("codigo", None)
        session.pop("usuario", None)
        return None
    return codigo, clave, grupo


def requiere_usuario(vista):
    @wraps(vista)
    def envoltura(*args, **kwargs):
        actual = usuario_actual()
        if actual is None:
            return redirect(url_for("login"))
        return vista(*actual, *args, **kwargs)
    return envoltura


def mensaje(texto):
    return render_template("mensaje_simple.html", mensaje=texto)


# ======================
#  RUTA: LOGIN (código + nombre)
# ======================
@app.route("/", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        codigo = normalizar_codigo(request.form.get("codigo"))
        nombre = limpiar_nombre(request.form.get("usuario"))
        try:
            if not codigo:
                raise ErrorGrupo("Escribe el código del grupo.")
            clave = entrar_o_registrar(codigo, nombre, request.form.get("pin", "").strip())
        except ErrorGrupo as e:
            return render_template("login.html", error=str(e), codigo=codigo, nombre=nombre)

        session["codigo"] = codigo
        session["usuario"] = clave

        # Si no tiene wishlist → primero la llena
        if not obtener_wishlist(codigo, clave):
            return redirect(url_for("wishlist"))
        return redirect(url_for("opciones"))

    # GET: el código puede venir en el enlace de invitación (/?codigo=XXXXXX)
    codigo = normalizar_codigo(request.args.get("codigo"))
    return render_template("login.html", codigo=codigo, nombre="")


# ======================
#  RUTA: CREAR / EDITAR WISHLIST PROPIA
# ======================
@app.route("/wishlist", methods=["GET", "POST"])
@requiere_usuario
def wishlist(codigo, clave, grupo):
    if request.method == "POST":
        todos = [
            request.form.get(f"item{i}", "").strip()
            for i in range(1, MAX_DESEOS + 1)
        ]
        # Los primeros 3 siempre se guardan; los extras solo si traen algo
        pos_viejas = [i for i in range(1, MAX_DESEOS + 1)
                      if i <= MIN_DESEOS or todos[i - 1]]
        lista = [todos[i - 1] for i in pos_viejas]
        guardar_wishlist(codigo, clave, lista)
        guardar_nota(codigo, clave, request.form.get("nota", ""))

        # Fotos: se conservan las que ya había (reubicadas), se quitan o se cambian
        previas = fotos_de(grupo, clave)
        existentes = leer_fotos(codigo, clave) if previas else {}
        nuevas, omitidas = {}, 0
        for nueva_pos, vieja in enumerate(pos_viejas, start=1):
            if request.form.get(f"quitar{vieja}") and f"foto{vieja}" not in request.files:
                continue
            archivo = request.files.get(f"foto{vieja}")
            datos = archivo.read(LARGO_MAX_FOTO + 1) if archivo and archivo.filename else b""
            if datos:
                mime = tipo_imagen(datos)
                if mime and len(datos) <= LARGO_MAX_FOTO:
                    nuevas[nueva_pos] = (mime, datos)
                    continue
                omitidas += 1
            if vieja in existentes and not request.form.get(f"quitar{vieja}"):
                nuevas[nueva_pos] = existentes[vieja]
        if previas or nuevas:
            guardar_fotos(codigo, clave, nuevas)
        if omitidas:
            flash("Una foto no se pudo subir (formato no válido o muy pesada). Lo demás sí se guardó.")
        return redirect(url_for("opciones"))

    lista_actual = obtener_wishlist(codigo, clave)
    while len(lista_actual) < 3:
        lista_actual.append("")

    # Ideas que la persona eligió en "¿No sabes qué pedir?": solo llenan huecos
    sugeridas = session.pop("sugerencias", [])
    huecos = [i for i, v in enumerate(lista_actual) if not v.strip()]
    for i, idea in zip(huecos, sugeridas):
        lista_actual[i] = idea
    for idea in sugeridas[len(huecos):]:
        if idea not in lista_actual and len(lista_actual) < MAX_DESEOS:
            lista_actual.append(idea)

    return render_template(
        "wishlist.html",
        nombre=nombre_de(grupo, clave),
        lista=lista_actual,
        max_deseos=MAX_DESEOS,
        con_foto=fotos_de(grupo, clave),
        clave=clave,
        nota=obtener_nota(codigo, clave),
        **contexto_grupo(grupo),
    )


# ======================
#  RUTA: ¿NO SABES QUÉ PEDIR? (encuesta + ideas dentro del presupuesto)
# ======================
@app.route("/ideas", methods=["GET", "POST"])
@requiere_usuario
def ideas_regalo(codigo, clave, grupo):
    ctx = contexto_grupo(grupo)
    elegido = {
        "intereses": request.form.getlist("intereses"),
        "necesidades": request.form.getlist("necesidades"),
        "estilos": request.form.getlist("estilos"),
    }

    if request.method == "POST":
        variante = _entero(request.form.get("variante"), 0)
        resultados = ideas.recomendar(
            elegido["intereses"], elegido["necesidades"], elegido["estilos"],
            ctx["pmin"], ctx["pmax"], semilla=f"{clave}-{variante}",
        )
        return render_template(
            "ideas.html", resultados=resultados, elegido=elegido,
            variante=variante + 1, **ctx, **_opciones_encuesta(),
        )

    return render_template(
        "ideas.html", resultados=None, elegido=elegido, variante=0,
        **ctx, **_opciones_encuesta(),
    )


def _opciones_encuesta():
    return {
        "lista_intereses": ideas.INTERESES,
        "lista_necesidades": ideas.NECESIDADES,
        "lista_estilos": ideas.ESTILOS,
    }


@app.route("/ideas/usar", methods=["POST"])
@requiere_usuario
def ideas_usar(codigo, clave, grupo):
    elegidas = []
    for valor in request.form.getlist("idea"):
        idea = ideas.POR_ID.get(_entero(valor, -1))
        if idea and idea["nombre"] not in elegidas:
            elegidas.append(idea["nombre"])
    session["sugerencias"] = elegidas[:5]
    return redirect(url_for("wishlist"))


# ======================
#  RUTA: OPCIONES
# ======================
@app.route("/opciones")
@requiere_usuario
def opciones(codigo, clave, grupo):
    if not obtener_wishlist(codigo, clave):
        return redirect(url_for("wishlist"))

    sorteado = grupo.get("estado") == "sorteado"
    visto = bool(_subdict(grupo, "vistos").get(clave))
    asignado_clave = _subdict(grupo, "asignaciones").get(clave)
    asignado = nombre_de(grupo, asignado_clave) if (visto and asignado_clave) else None

    nombres = sorted(
        (nombre_de(grupo, c) for c in participantes_de(grupo)),
        key=lambda n: n.lower(),
    )

    return render_template(
        "opciones.html",
        user=nombre_de(grupo, clave),
        sorteado=sorteado,
        asignado=asignado,
        participantes=nombres,
        **contexto_grupo(grupo),
    )


# ======================
#  RUTA: ¿QUIÉN ME TOCÓ?
# ======================
@app.route("/asignar")
@requiere_usuario
def asignar(codigo, clave, grupo):
    if grupo.get("estado") != "sorteado":
        return mensaje(
            f"El sorteo de «{grupo.get('nombre', 'tu grupo')}» todavía no se hace. "
            "Cuando todos se hayan registrado, el organizador lo hará y aquí "
            "podrás ver quién te tocó."
        )

    asignado = _subdict(grupo, "asignaciones").get(clave)
    if not asignado:
        return mensaje(
            "Te uniste después del sorteo, así que no tienes amigo secreto. "
            "Pídele al organizador que repita el sorteo."
        )

    ref_grupo(codigo, "vistos", clave).set(True)

    return render_template(
        "asignado.html",
        nombre=nombre_de(grupo, clave),
        asignado=nombre_de(grupo, asignado),
        **contexto_grupo(grupo),
    )


# ======================
#  RUTA: SERVIR FOTOS (solo dueño o quien ya vio que le tocó)
# ======================
@app.route("/foto/<clave_dueno>/<int:n>")
@requiere_usuario
def ver_foto(codigo, clave, grupo, clave_dueno, n):
    es_dueno = clave_dueno == clave
    le_toca = (
        grupo.get("estado") == "sorteado"
        and _subdict(grupo, "asignaciones").get(clave) == clave_dueno
        and bool(_subdict(grupo, "vistos").get(clave))
    )
    if not (es_dueno or le_toca) or n not in fotos_de(grupo, clave_dueno):
        abort(404)
    v = ref_fotos(codigo, clave_dueno, f"f{n}").get()
    try:
        datos = base64.b64decode(v["d"])
        mime = v["m"]
    except (KeyError, TypeError, ValueError):
        abort(404)
    r = Response(datos, mimetype=mime)
    r.headers["Cache-Control"] = "private, max-age=300"
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return r


@app.errorhandler(413)
def demasiado_grande(_e):
    flash("Las fotos pesan demasiado. Intenta con menos o más pequeñas.")
    return redirect(url_for("wishlist"))


# ======================
#  RUTA: VER WISHLIST DEL AMIGO SECRETO
# ======================
@app.route("/ver_wishlist")
@requiere_usuario
def ver_wishlist(codigo, clave, grupo):
    asignado = _subdict(grupo, "asignaciones").get(clave)
    visto = bool(_subdict(grupo, "vistos").get(clave))

    if grupo.get("estado") != "sorteado" or not asignado or not visto:
        return mensaje(
            "Aún no conoces a tu amigo secreto. Primero ve a '¿Quién me tocó?'."
        )

    nombre_amigo = nombre_de(grupo, asignado)
    todo = obtener_wishlist(codigo, asignado)
    lista = [x for x in todo if x]

    if not lista:
        return mensaje(
            f"Tu amigo secreto ({nombre_amigo}) aún no ha registrado su wishlist."
        )

    return render_template(
        "ver_wishlist.html",
        amigo=nombre_amigo,
        lista=[(i, x) for i, x in enumerate(todo, start=1) if x],
        con_foto=fotos_de(grupo, asignado),
        clave_amigo=asignado,
        nota=obtener_nota(codigo, asignado),
        **contexto_grupo(grupo),
    )


# ======================
#  RUTA: MINI MANUAL (pública)
# ======================
@app.route("/manual")
def manual():
    return render_template("manual.html", pmin=PRESUPUESTO_MIN_DEFECTO,
                           pmax=PRESUPUESTO_MAX_DEFECTO)


# ======================
#  RUTA: "VER A QUIÉN LE TOCÓ A CADA QUIÉN" (es una broma: no enseña nada)
# ======================
FRASES_TROLL = [
    "¿De verdad creíste que te lo iba a enseñar?",
    "Qué curioso saliste, {nombre}.",
    "Error 404: chisme no encontrado.",
    "Ni el organizador sabe. Calma, ya llegará tu regalo.",
    "Aquí no hay spoilers. Mejor ve pensando en el regalo de tu amigo secreto.",
    "Te vi intentándolo, {nombre}.",
    "Los secretos se quedan en el secreto. Buen intento.",
]


@app.route("/troll")
@requiere_usuario
def troll(codigo, clave, grupo):
    nombre = nombre_de(grupo, clave)
    return render_template(
        "troll.html", frase=random.choice(FRASES_TROLL).format(nombre=nombre)
    )


# ======================
#  RUTA: LOGOUT
# ======================
@app.route("/logout")
def logout():
    session.pop("codigo", None)
    session.pop("usuario", None)
    return redirect(url_for("login"))


# ======================
#  PANEL DEL ORGANIZADOR (/admin)
# ======================

def _token_admin() -> str:
    # Derivado de la contraseña: aunque alguien conozca SECRET_KEY,
    # no puede fabricar una sesión de organizador sin la contraseña.
    return hmac.new(
        ADMIN_PASSWORD.encode(), b"amigo-secreto-admin", hashlib.sha256
    ).hexdigest()


def es_admin() -> bool:
    token = session.get("admin")
    return (
        bool(ADMIN_PASSWORD)
        and isinstance(token, str)
        and hmac.compare_digest(token, _token_admin())
    )


def requiere_admin(vista):
    @wraps(vista)
    def envoltura(*args, **kwargs):
        if not es_admin():
            return redirect(url_for("admin"))
        return vista(*args, **kwargs)
    return envoltura


def _orden_intercambio(asignaciones: dict) -> list:
    """Orden de entrega: arranca en alguien al azar y sigue la cadena del sorteo."""
    rng = random.SystemRandom()
    pendientes = set(asignaciones)
    orden = []
    while pendientes:
        actual = rng.choice(sorted(pendientes))
        while actual in pendientes:
            pendientes.discard(actual)
            orden.append(actual)
            actual = asignaciones.get(actual)
    return orden


def _estado_intercambio(grupo):
    """None si no ha empezado; si no, {paso, total, terminado}."""
    inter = _subdict(grupo, "intercambio")
    orden = inter.get("orden")
    if not isinstance(orden, list) or not orden:
        return None
    paso = _entero(inter.get("paso"), 0)
    return {"paso": paso, "total": len(orden), "terminado": paso >= len(orden)}


def _vista_grupo(codigo, grupo):
    wishlists = _subdict(grupo, "wishlists")
    vistos = _subdict(grupo, "vistos")
    participantes = [
        {
            "clave": clave,
            "nombre": nombre_de(grupo, clave),
            "wishlist": bool(wishlists.get(clave)),
            "visto": bool(vistos.get(clave)),
        }
        for clave in participantes_de(grupo)
    ]
    participantes.sort(key=lambda p: p["nombre"].lower())
    enlace = url_for("login", codigo=codigo, _external=True)
    manual_url = url_for("manual", _external=True)
    nombre = grupo.get("nombre", "")
    pmin, pmax = presupuesto_de(grupo)
    fecha = info_fecha(grupo)
    invitacion = (
        f"🎁 ¡Únete al intercambio «{nombre}»!\n"
        f"1) Entra a {enlace}\n"
        f"2) Código del grupo: {codigo} (ya viene en el enlace)\n"
        f"3) Escribe tu nombre, inventa un PIN de 4 números y pon tus deseos\n"
        f"💰 Presupuesto: de ${pmin} a ${pmax} pesos\n"
        + (f"📅 Fecha del intercambio: {fecha['texto']}\n" if fecha else "")
        + f"❓ ¿Dudas? Lee el mini manual: {manual_url}"
    )
    return {
        "codigo": codigo,
        "nombre": nombre,
        "sorteado": grupo.get("estado") == "sorteado",
        "creado": grupo.get("creado", 0),
        "pmin": pmin,
        "pmax": pmax,
        "fecha_iso": grupo.get("fecha", FECHA_DEFECTO) or "",
        "hora_iso": grupo.get("hora") or HORA_DEFECTO,
        "fecha": fecha,
        "intercambio": _estado_intercambio(grupo),
        "participantes": participantes,
        "enlace": enlace,
        "invitacion": invitacion,
    }


@app.route("/admin", methods=["GET", "POST"])
def admin():
    if not ADMIN_PASSWORD:
        return render_template("admin_login.html", sin_configurar=True)

    if not es_admin():
        if request.method == "POST":
            intento = request.form.get("password", "")
            if hmac.compare_digest(intento.encode(), ADMIN_PASSWORD.encode()):
                session["admin"] = _token_admin()
                return redirect(url_for("admin"))
            return render_template("admin_login.html", error="Contraseña incorrecta.")
        return render_template("admin_login.html")

    grupos = [_vista_grupo(c, g) for c, g in listar_grupos().items() if isinstance(g, dict)]
    grupos.sort(key=lambda g: g["creado"])
    return render_template("admin.html", grupos=grupos, minimo=MIN_PARTICIPANTES)


@app.route("/admin/grupos/nuevo", methods=["POST"])
@requiere_admin
def admin_nuevo_grupo():
    nombre = limpiar_nombre(request.form.get("nombre")) or "Intercambio"
    try:
        codigo = crear_grupo(nombre)
        flash(f"Grupo «{nombre}» creado. Código: {codigo}")
    except ErrorGrupo as e:
        flash(f"{e}")
    return redirect(url_for("admin"))


@app.route("/admin/grupos/<codigo>/config", methods=["POST"])
@requiere_admin
def admin_config(codigo):
    try:
        guardar_config(
            codigo,
            request.form.get("fecha"),
            request.form.get("hora"),
            request.form.get("pmin"),
            request.form.get("pmax"),
        )
        flash("Fecha, hora y presupuesto guardados.")
    except ErrorGrupo as e:
        flash(f"{e}")
    return redirect(url_for("admin"))


@app.route("/admin/grupos/<codigo>/sortear", methods=["POST"])
@requiere_admin
def admin_sortear(codigo):
    try:
        sortear_grupo(codigo)
        flash("¡Sorteo hecho! Ya cada quien puede ver quién le tocó.")
    except ErrorGrupo as e:
        flash(f"{e}")
    return redirect(url_for("admin"))


# ======================
#  ADMIN: MODO "EMPEZAR INTERCAMBIO" (pasar el teléfono de mano en mano)
# ======================
def _grupo_sorteado_o_none(codigo):
    grupo = obtener_grupo(codigo)
    if grupo is None or grupo.get("estado") != "sorteado":
        return None
    return grupo


@app.route("/admin/grupos/<codigo>/intercambio")
@requiere_admin
def admin_intercambio(codigo):
    grupo = _grupo_sorteado_o_none(codigo)
    if grupo is None:
        flash("Primero hay que hacer el sorteo.")
        return redirect(url_for("admin"))
    inter = _subdict(grupo, "intercambio")
    orden = inter.get("orden")
    if not isinstance(orden, list) or not orden:
        return redirect(url_for("admin"))
    paso = max(0, _entero(inter.get("paso"), 0))
    total = len(orden)
    asign = _subdict(grupo, "asignaciones")
    datos = {"codigo": codigo, "grupo_nombre": grupo.get("nombre", ""),
             "total": total, "paso": paso, "terminado": paso >= total}
    if paso < total:
        da = orden[paso]
        datos.update(
            numero=paso + 1,
            da=nombre_de(grupo, da),
            recibe=nombre_de(grupo, asign.get(da, "")),
            ultimo=paso == total - 1,
        )
    return render_template("intercambio.html", **datos)


@app.route("/admin/grupos/<codigo>/intercambio/empezar", methods=["POST"])
@requiere_admin
def admin_intercambio_empezar(codigo):
    grupo = _grupo_sorteado_o_none(codigo)
    if grupo is None:
        flash("Primero hay que hacer el sorteo.")
        return redirect(url_for("admin"))
    inter = _subdict(grupo, "intercambio")
    if not (isinstance(inter.get("orden"), list) and inter.get("orden")):
        orden = _orden_intercambio(_subdict(grupo, "asignaciones"))
        ref_grupo(codigo, "intercambio").set({"orden": orden, "paso": 0})
    return redirect(url_for("admin_intercambio", codigo=codigo))


@app.route("/admin/grupos/<codigo>/intercambio/siguiente", methods=["POST"])
@requiere_admin
def admin_intercambio_siguiente(codigo):
    grupo = _grupo_sorteado_o_none(codigo)
    if grupo is None:
        return redirect(url_for("admin"))
    inter = _subdict(grupo, "intercambio")
    total = len(inter.get("orden") or [])
    actual = _entero(inter.get("paso"), 0)
    # Solo avanza si la pantalla estaba en el paso vigente (evita doble toque)
    if total and _entero(request.form.get("paso"), -1) == actual and actual < total:
        ref_grupo(codigo, "intercambio", "paso").set(actual + 1)
    return redirect(url_for("admin_intercambio", codigo=codigo))


@app.route("/admin/grupos/<codigo>/intercambio/reiniciar", methods=["POST"])
@requiere_admin
def admin_intercambio_reiniciar(codigo):
    if obtener_grupo(codigo) is not None:
        ref_grupo(codigo, "intercambio").delete()
        flash("Intercambio reiniciado. Puedes volver a empezarlo.")
    return redirect(url_for("admin"))



@app.route("/admin/grupos/<codigo>/reabrir", methods=["POST"])
@requiere_admin
def admin_reabrir(codigo):
    if obtener_grupo(codigo) is not None:
        reabrir_grupo(codigo)
        flash("Sorteo borrado. El grupo vuelve a aceptar personas.")
    return redirect(url_for("admin"))


@app.route("/admin/grupos/<codigo>/eliminar", methods=["POST"])
@requiere_admin
def admin_eliminar_grupo(codigo):
    grupo = obtener_grupo(codigo)
    if grupo is not None:
        ref_grupo(codigo).delete()
        ref_fotos(codigo).delete()
        flash(f"Grupo «{grupo.get('nombre', codigo)}» eliminado.")
    return redirect(url_for("admin"))


@app.route("/admin/grupos/<codigo>/participantes/<clave>/eliminar", methods=["POST"])
@requiere_admin
def admin_eliminar_participante(codigo, clave):
    grupo = obtener_grupo(codigo)
    if grupo is None or clave not in participantes_de(grupo):
        return redirect(url_for("admin"))
    if grupo.get("estado") == "sorteado":
        flash("No se puede quitar a nadie después del sorteo. Primero reabre el grupo.")
        return redirect(url_for("admin"))
    ref_grupo(codigo, "participantes", clave).delete()
    ref_grupo(codigo, "wishlists", clave).delete()
    ref_grupo(codigo, "notas", clave).delete()
    guardar_fotos(codigo, clave, {})
    flash(f"Se quitó a {nombre_de(grupo, clave)} del grupo «{grupo.get('nombre', '')}».")
    return redirect(url_for("admin"))


@app.route("/admin/grupos/<codigo>/participantes/<clave>/pin", methods=["POST"])
@requiere_admin
def admin_reiniciar_pin(codigo, clave):
    grupo = obtener_grupo(codigo)
    if grupo is None or clave not in participantes_de(grupo):
        return redirect(url_for("admin"))
    ref_grupo(codigo, "participantes", clave).update(
        {"pin_hash": None, "pin_sal": None, "fallos": None, "bloqueo": None}
    )
    flash(
        f"PIN de {nombre_de(grupo, clave)} reiniciado. La próxima vez que entre "
        "con su nombre podrá elegir uno nuevo. Hazlo cuando esa persona esté lista "
        "para entrar, para que nadie más se le adelante."
    )
    return redirect(url_for("admin"))


@app.route("/admin/salir")
def admin_salir():
    session.pop("admin", None)
    return redirect(url_for("admin"))


# ======================
#  EJECUCIÓN (LOCAL O RENDER)
# ======================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))  # Render le pasa el puerto por env
    app.run(host="0.0.0.0", port=port)

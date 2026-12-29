"""Cierre de allocation y tarifas convenio — Tourplan NX.

App local (Streamlit) que corre en la PC de cada persona. Busca el hotel en el
registro (hoja ALLOCATIONS), arma el pedido (fechas + allocations) y lo escribe
en la cola (hoja COLA) del Google Sheet. Los pedidos nuevos se cargan siempre en modo
aplicar (el modo lectura ya no se ofrece en la interfaz; el runner sigue entendiendo filas con MODO lectura).

Interfaz: barra superior (Nuevo pedido / Cola / Historial / usuario) y un flujo de 3 pasos
(1 Hotel, 2 Fechas y alcance, 3 Revisar y enviar), según el esquema de pantallas.
«Enviar a la cola» solo escribe el pedido; «Enviar y ejecutar» y «Ejecutar pendientes» lanzan
runner.py, que usa el MODO de cada fila (aplicar: toma el pedido y cierra en Tourplan). Escribir en Producción exige autorización explícita en la
Configuración.

La configuración (credenciales de Tourplan, URL del Sheet, entorno) se guarda por
PC en ~/.tourplan-allocation (ver common/user_config.py).
"""
import html
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import date, datetime
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

from common.abort import ABORT_EXIT_CODE
from allocation import cola, fechas as fch, registro
from allocation.constantes import (
    EXCLUDED_OPTIONS, HOJA_ALLOCATIONS, HOJA_COLA, HOJA_HABITACIONES, MODO_APLICAR, SHEET_URL_DEFAULT,
    URLS_ENTORNO, URL_PRODUCCION,
)
from common import user_config
from common.sheets_client import conectar_sheets

REPO_ROOT = Path(__file__).resolve().parent

# Cada corrida del runner tiene su carpeta (corrida.log, estado.json, screenshots/) en LOGS_DIR; alimenta el Historial.
LOGS_DIR = Path(user_config.CONFIG_DIR) / "logs"
GUARDAR_CORRIDAS = 30
LATIDO_MAX = 20      # segundos sin latido de estado.json: el proceso se considera muerto

_calendario = components.declare_component(
    "calendario_fechas", path=str(REPO_ROOT / "components" / "calendario"))

CANT_COLA = 15        # pedidos que muestra la cola por defecto (los más recientes)
INTERVALO_COLA = 10  # segundos entre lecturas automáticas de la hoja COLA
INTERVALO_BADGE_FUERA = 30  # ídem, para el globito de «Cola» cuando se está en otra vista

# Claves de widgets que deben sobrevivir al cambio de paso (Streamlit descarta el
# estado de los widgets que no se dibujan en una corrida).
_CLAVES_PERSISTENTES = ("texto_fechas", "origen", "consulta")


def hoy():
    return date.today()


def fmt_fecha(f):
    return f.strftime("%d/%m/%Y")


def fmt_rangos(fechas):
    partes = []
    for a, b in fch.agrupar_rangos(fechas):
        partes.append(fmt_fecha(a) if a == b else f"{fmt_fecha(a)} al {fmt_fecha(b)}")
    return partes


def esc(txt):
    return html.escape(str(txt if txt is not None else ""))


# ── Estilos ───────────────────────────────────────────────────────────────

CSS = """
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=IBM+Plex+Sans:wght@400;500;600;700&display=swap');
:root { --acc:#1d5bbf; --acc-bg:#e6edfa; --bd:#e1e4e8; --mut:#6b7280; --ok:#1f7a45; --ok-bg:#e3f4ea; }
[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"], header[data-testid="stHeader"],
[data-testid="stToolbar"], [data-testid="stDecoration"] { display:none !important; }
.stApp, .stApp p, .stApp label, .stApp input, .stApp button, .stApp textarea,
.stApp [data-testid="stMarkdownContainer"] { font-family:'IBM Plex Sans', system-ui, sans-serif; }
.block-container, [data-testid="stMainBlockContainer"] { max-width:100% !important; padding:0 0 .4rem 0 !important; }
.stMain, [data-testid="stMain"], [data-testid="stAppViewContainer"] > section { padding-top:0 !important; }
/* los bloques <style> no ocupan espacio; el HTML crudo recupera el margen que Streamlit le resta */
[data-testid="stElementContainer"]:has(style) { display:none !important; }
[data-testid="stMarkdownContainer"] > div.ayuda, [data-testid="stMarkdownContainer"] > div.aviso-ambar,
[data-testid="stMarkdownContainer"] > div.noreg, [data-testid="stMarkdownContainer"] > div.resumen,
[data-testid="stMarkdownContainer"] > div.alloc-txt, [data-testid="stMarkdownContainer"] > div.res { margin-bottom:1rem; }
.mono, code, .stApp input.mono { font-family:'IBM Plex Mono', ui-monospace, monospace !important; }

/* ventanas bajas (o navegador con zoom/escala): se reduce todo para que no haya scroll vertical */
@media (max-height: 860px) { [data-testid="stMainBlockContainer"] { zoom: .9; } }
@media (max-height: 780px) { [data-testid="stMainBlockContainer"] { zoom: .8; } }
@media (max-height: 700px) { [data-testid="stMainBlockContainer"] { zoom: .72; } }
@media (max-height: 620px) { [data-testid="stMainBlockContainer"] { zoom: .64; } }

/* barra superior */
.st-key-topbar { background:#fff; border-bottom:1px solid var(--bd); padding:0 3vw; min-height:60px; display:flex; flex-direction:column; justify-content:center; }
.st-key-topbar [data-testid="stHorizontalBlock"] { align-items:center; gap:.4rem; }
.st-key-topbar .titulo { font-size:1.2rem; font-weight:600; white-space:nowrap; }
.st-key-topbar button { border-radius:8px; font-weight:500; padding:.35rem 1rem; }
.st-key-topbar [data-testid="stBaseButton-primary"] { background:var(--acc-bg); color:var(--acc); border:none; box-shadow:none; }
.st-key-topbar [data-testid="stBaseButton-tertiary"] { color:#374151; }
.st-key-badge_cola { display:none; }
.st-key-page { padding:12px 3vw 0 3vw; gap:.6rem; }
.entorno { font-size:.78rem; font-weight:600; padding:.2rem .6rem; border-radius:999px; background:#eceef1; color:#4b5563; }
.entorno.prod { background:#fde8e8; color:#9b1c1c; }

/* tarjetas */
[class*="st-key-card"] { background:#fff; border:1px solid var(--bd) !important; border-radius:14px; padding:.65rem 1rem; }
[class*="st-key-card"] [data-testid="stVerticalBlock"] { gap:.35rem; }
.st-key-card_ficha { min-height:380px; }
.etiqueta-seccion { font-size:.75rem; letter-spacing:.06em; text-transform:uppercase; color:var(--mut); font-weight:600; }
.ayuda { color:var(--mut); font-size:.8rem; line-height:1.3; }
.ayuda code { font-size:.8rem; }

/* indicador de pasos */
.pasos { display:flex; align-items:center; gap:12px; margin:0 0 6px 0; font-size:.98rem; }
.pasos .p { display:flex; align-items:center; gap:10px; color:var(--mut); }
.pasos .n { width:30px; height:30px; border-radius:50%; border:1.5px solid #c9ced6; display:flex; align-items:center; justify-content:center; font-weight:600; background:#fff; }
.pasos .p.act { color:var(--acc); font-weight:600; } .pasos .p.act .n { background:var(--acc); color:#fff; border-color:var(--acc); }
.pasos .p.ok { color:var(--ok); font-weight:600; } .pasos .p.ok .n { background:var(--ok); color:#fff; border-color:var(--ok); }
.pasos .linea { width:54px; height:1.5px; background:#c9ced6; }

/* paso 1: resultados y ficha */
[class*="st-key-res_"] { position:relative; }
[class*="st-key-res_"] [data-testid="stElementContainer"]:has(button) { position:absolute; inset:0; margin:0; width:100% !important; height:100% !important; }
[class*="st-key-res_"] [data-testid="stButton"] { width:100% !important; height:100% !important; }
[class*="st-key-res_"] button { position:absolute; inset:0; opacity:0; width:100%; height:100%; cursor:pointer; }
.res { background:#fff; border:1px solid var(--bd); border-radius:12px; padding:.55rem 1rem; display:flex; justify-content:space-between; align-items:center; gap:10px; }
.res.sel { border:2px solid var(--acc); }
.res .nom { font-weight:600; font-size:1.02rem; } .res .met { color:var(--mut); font-size:.88rem; }
.tag { font-size:.82rem; font-weight:600; padding:.18rem .65rem; border-radius:999px; white-space:nowrap; }
.tag.verde { background:var(--ok-bg); color:var(--ok); } .tag.gris { background:#eceef1; color:#4b5563; } .tag.ambar { background:#fdf0d5; color:#8a5a00; }
.noreg { background:#fdeeee; border:1px solid #f3c9c9; border-radius:12px; padding:.9rem 1.1rem; color:#7f1d1d; }
.noreg b { display:block; margin-bottom:.2rem; font-size:1.02rem; }
.ficha-cab { display:flex; justify-content:space-between; align-items:flex-start; border-bottom:1px solid var(--bd); padding-bottom:.8rem; margin-bottom:.4rem; }
.ficha-cab .nom { font-size:1.35rem; font-weight:600; line-height:1.2; }
.ficha-cab .cod { color:var(--mut); font-family:'IBM Plex Mono', monospace; }
.mini { border:1px solid var(--bd); border-radius:12px; padding:.5rem .9rem; margin-bottom:.45rem; line-height:1.4; }
.mini .t { font-weight:600; font-size:1.02rem; }
.mini .m { font-family:'IBM Plex Mono', monospace; color:var(--mut); font-size:.85rem; }

/* paso 2 */
.badge-verde { background:var(--ok-bg); color:var(--ok); font-weight:600; border-radius:10px; padding:.55rem .8rem; text-align:center; white-space:nowrap; }
.st-key-texto_fechas input, .st-key-origen input { font-family:'IBM Plex Mono', monospace; }
.st-key-origen input { font-family:'IBM Plex Sans', sans-serif; }
.alloc-txt .t { font-weight:600; line-height:1.3; } .alloc-txt .m { color:var(--mut); font-size:.88rem; line-height:1.4; }

/* paso 3 */
.resumen { display:grid; grid-template-columns:150px 1fr; row-gap:.45rem; align-items:baseline; }
.resumen .k { color:var(--mut); }
.rango { display:inline-block; background:var(--acc-bg); color:var(--acc); font-family:'IBM Plex Mono', monospace; font-size:.9rem; border-radius:8px; padding:.2rem .6rem; margin:0 .4rem .3rem 0; }
.paso-n { display:flex; gap:.7rem; margin:.35rem 0; line-height:1.4; }
.paso-n .num { flex:0 0 28px; height:28px; border-radius:50%; background:#eceef1; display:flex; align-items:center; justify-content:center; font-weight:600; font-size:.85rem; }
.aviso-ambar { background:#fdf0d5; color:#6b4500; border-radius:10px; padding:.8rem 1rem; }

[class*="st-key-enviar_cola"] button:not(:disabled) { border-color:var(--acc); color:var(--acc); background:#fff; }

/* cola */
.st-key-cola_tabla { background:#fff; border:1px solid var(--bd); border-radius:14px; overflow:auto; flex:none !important; height:calc(100vh - 330px); min-height:280px; }
table.cola { width:100%; border-collapse:collapse; font-size:.93rem; table-layout:fixed; }
table.cola th { background:#f6f7f9; text-align:left; padding:.65rem .9rem; font-weight:600; border-bottom:1px solid var(--bd); white-space:nowrap; position:sticky; top:0; }
table.cola td { padding:.5rem .9rem; border-bottom:1px solid #eef0f2; vertical-align:middle; }
table.cola tr:last-child td { border-bottom:none; }
table.cola .hotel { font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; } table.cola .na { color:#9ca3af; }
table.cola .obs { color:#374151; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.st-key-consola_caja { background:#fff; border:1px solid var(--bd); border-radius:14px; padding:.2rem; flex:none !important; height:calc(100vh - 330px); min-height:280px; overflow:hidden; }
.consola { display:flex; flex-direction:column-reverse; overflow:auto; height:calc(100vh - 348px); min-height:262px; }
.consola pre { margin:0; padding:.6rem .8rem; font-family:'IBM Plex Mono', monospace; font-size:.78rem; line-height:1.35; white-space:pre-wrap; word-break:break-word; color:#1f2937; }
.consola pre.vacia { color:var(--mut); font-family:inherit; font-size:.88rem; }
.pill { font-size:.8rem; font-weight:700; padding:.2rem .65rem; border-radius:999px; white-space:nowrap; display:inline-block; }
.pill.PENDIENTE { background:#e8eaee; color:#4b5563; } .pill.EN_CURSO { background:#e0e9fb; color:#1a3f8f; }
.pill.OK { background:var(--ok-bg); color:var(--ok); } .pill.SALTEADO { background:#fdeec8; color:#7a4e00; }
.pill.NO_APLICA { background:#eceef1; color:#6b7280; } .pill.ERROR { background:#fbe1e1; color:#9b1c1c; } .pill.OTRO { background:#eceef1; color:#4b5563; }
"""


def _inyectar_css(extra=""):
    st.markdown(f"<style>{CSS}{extra}</style>", unsafe_allow_html=True)


def card(clave):
    """Tarjeta blanca con borde fino y esquinas redondeadas."""
    return st.container(border=False, key=f"card_{clave}")


# ── Acceso al Sheet ───────────────────────────────────────────────────────

def _conectar(hoja):
    cfg = user_config.cargar()
    if not cfg["sheet_url"]:
        raise ValueError("Falta la URL del Google Sheet en la Configuración.")
    return conectar_sheets(cfg["sheet_url"], hoja, user_config.CREDENTIALS_PATH, user_config.TOKEN_PATH)


def _cargar_registro(forzar=False):
    """Lee ALLOCATIONS una vez por sesión (botón "Recargar" para refrescar)."""
    if forzar or "registro" not in st.session_state:
        try:
            with st.spinner("Leyendo el registro de allocations..."):
                allocs, hoteles = registro.cargar_registro(_conectar(HOJA_ALLOCATIONS))
            st.session_state["registro"] = {"allocs": allocs, "hoteles": hoteles, "error": None,
                                            "habitaciones": [], "hab_error": None}
        except Exception as e:  # se muestra en pantalla, no se rompe la app
            st.session_state["registro"] = {"allocs": [], "hoteles": [], "error": str(e),
                                            "habitaciones": [], "hab_error": None}
        else:
            try:    # la pestaña HABITACIONES solo hace falta para «Tarifas a cerrar» = ELEGIR
                st.session_state["registro"]["habitaciones"] = registro.cargar_habitaciones(_conectar(HOJA_HABITACIONES))
            except Exception as e:
                st.session_state["registro"]["hab_error"] = str(e)
    return st.session_state["registro"]


def _clave_hotel(h):
    return h.codigo or h.nombre


def _hotel_elegido():
    clave = st.session_state.get("hotel_clave")
    if clave is None:
        return None
    for h in st.session_state.get("registro", {}).get("hoteles", []):
        if _clave_hotel(h) == clave:
            return h
    return None


def _ir_paso(n):
    st.session_state["vista"] = "nuevo"
    st.session_state["paso"] = n


def _set_vista(v):
    st.session_state["vista"] = v


# ── Estado del pedido ─────────────────────────────────────────────────────

def _resetear_pedido():
    for k in ("sel_fechas", "texto_fechas", "_nuevo_texto", "cal_last", "origen",
              "avisos_texto", "alloc_elegidas"):
        st.session_state.pop(k, None)
    for k in [k for k in st.session_state if k.startswith("chk_") or k.startswith("hab_")]:
        del st.session_state[k]


def _elegir_hotel(clave):
    st.session_state["hotel_sel"] = clave


def _continuar_a_fechas(clave, hotel):
    """Confirma el hotel; si cambió, empieza un pedido nuevo con todas las allocations marcadas."""
    if st.session_state.get("hotel_clave") != clave:
        _resetear_pedido()
        st.session_state["hotel_clave"] = clave
        st.session_state["chk_todas"] = True
        for i in range(len(hotel.allocations)):
            st.session_state[f"chk_{i}"] = True
    _ir_paso(2)


def _on_todas(n):
    v = st.session_state["chk_todas"]
    for i in range(n):
        st.session_state[f"chk_{i}"] = v


def _on_alloc(n):
    st.session_state["chk_todas"] = all(st.session_state.get(f"chk_{i}") for i in range(n))


def _texto_cambio():
    res = fch.interpretar(st.session_state.get("texto_fechas", ""), hoy())
    st.session_state["sel_fechas"] = res.fechas
    st.session_state["avisos_texto"] = res


def _por_definir(elegidas):
    """Allocations que cierran tarifa pero no tienen definido el alcance («Tarifas a cerrar» vacío, u OTRO sin
    «Habitaciones a cerrar»): no se pueden enviar."""
    return [a for a in elegidas if a.cierra_tarifa and (
        not a.tarifas.strip()
        or (a.tarifas.strip().upper() == "OTRO" and not a.habitaciones_a_cerrar.strip()))]


def _usa_elegir(elegidas):
    """Alguna allocation elegida cierra tarifa con «Tarifas a cerrar» = ELEGIR (las habitaciones se eligen al cargar)."""
    return any(a.cierra_tarifa and a.tarifas.strip().upper() == "ELEGIR" for a in elegidas)


def _habitaciones_catalogo(hotel):
    """Habitaciones del hotel en la pestaña HABITACIONES."""
    return registro.habitaciones_de(st.session_state.get("registro", {}).get("habitaciones", []), hotel.codigo)


def _habitaciones_marcadas(hotel):
    """Códigos de las habitaciones tildadas en el paso 2 (solo si se usa ELEGIR)."""
    return [h.codigo for j, h in enumerate(_habitaciones_catalogo(hotel)) if st.session_state.get(f"hab_{j}")]


def _on_hab_todas(n):
    v = st.session_state["hab_todas"]
    for j in range(n):
        st.session_state[f"hab_{j}"] = v


def _on_hab(n):
    st.session_state["hab_todas"] = all(st.session_state.get(f"hab_{j}") for j in range(n))


def _habitacion_txt(a):
    return a.desc_habitacion or a.habitacion or a.codigo


def _tarifa_txt(a):
    if not a.cierra_tarifa:
        return "no cierra"
    if a.tarifas.strip().upper() == "ELEGIR":
        return "ELEGIR (se eligen al cargar el pedido)"
    if a.tarifas.strip().upper() == "OTRO":
        return f"OTRO ({a.habitaciones_a_cerrar.strip() or 'sin habitaciones'})"
    return a.tarifas or "—"


def _vigente_txt(a):
    return fmt_fecha(a.vigente_hasta) if a.vigente_hasta else (a.vigente_hasta_txt or "sin dato")


# ── Barra superior y pasos ────────────────────────────────────────────────

@st.dialog("Configuración")
def dialogo_configuracion():
    st.caption("Se guarda en esta computadora (no se sube al repositorio ni se comparte).")
    cfg = user_config.cargar()
    with st.form("form_configuracion"):
        nombre = st.text_input("Tu nombre (aparece en «Cargado por» y «Tomado por»)", value=cfg["nombre"])
        sheet_url = st.text_input("URL del Google Sheet", value=cfg["sheet_url"])
        entorno = st.radio(
            "Entorno de Tourplan", ["test", "produccion"],
            index=0 if cfg["entorno"] == "test" else 1, horizontal=True,
            format_func=lambda e: f"{e.title()} — {URLS_ENTORNO[e]}")
        c1, c2 = st.columns(2)
        with c1:
            tp_usuario = st.text_input("Usuario Tourplan", value=cfg["tp_usuario"])
        with c2:
            tp_password = st.text_input("Password Tourplan", value=cfg["tp_password"], type="password")
        headless = st.checkbox("Correr Chrome sin ventana visible (headless)", value=bool(cfg["headless"]))
        sonido = st.checkbox("Avisar con un sonido cuando termine la corrida (solo Windows)", value=bool(cfg["sonido"]))
        prod_ok = st.checkbox(
            "Autorizo escribir en Producción (solo cuenta si el entorno elegido es Producción)",
            value=bool(cfg["produccion_confirmada"]),
            help="Sin esta casilla, el modo aplicar se niega a escribir en Producción. Dejala destildada mientras se prueba.")
        minutos = st.number_input("Minutos para considerar un pedido EN CURSO como abandonado",
                                  min_value=1, value=int(cfg["minutos_abandono"]))
        if st.form_submit_button("Guardar", type="primary", use_container_width=True):
            user_config.guardar({
                "nombre": nombre, "sheet_url": sheet_url, "entorno": entorno,
                "tp_usuario": tp_usuario, "tp_password": tp_password,
                "headless": headless, "sonido": bool(sonido), "minutos_abandono": int(minutos),
                "produccion_confirmada": bool(prod_ok)})
            st.rerun()
    ruta = Path(user_config.CREDENTIALS_PATH)
    if ruta.exists():
        st.caption(f"Credenciales de Google (OAuth): `{ruta}`")
    else:
        st.warning(f"Falta el archivo de credenciales OAuth de Google: copialo a `{ruta}` (ver README).")


def render_topbar():
    cfg = user_config.cargar()
    vista = st.session_state["vista"]
    with st.container(key="topbar"):
        c_tit, c_nuevo, c_cola, c_hist, c_esp, c_env, c_sheet, c_user = st.columns([2.3, 1.3, 1.05, 1.0, 2.55, 1.1, 1.2, 2.2])
        c_tit.markdown('<span class="titulo">Cierre de allocation</span>', unsafe_allow_html=True)
        c_nuevo.button("Nuevo pedido", key="tab_nuevo", use_container_width=True,
                       type="primary" if vista == "nuevo" else "tertiary",
                       on_click=_set_vista, args=("nuevo",))
        c_cola.button("Cola", key="tab_cola", use_container_width=True,
                      type="primary" if vista == "cola" else "tertiary",
                      on_click=_set_vista, args=("cola",))
        c_hist.button("Historial", key="tab_historial", use_container_width=True,
                      type="primary" if vista == "historial" else "tertiary",
                      on_click=_set_vista, args=("historial",))
        prod = cfg["entorno"] == "produccion"
        c_env.markdown(f'<span class="entorno{" prod" if prod else ""}">{"PRODUCCIÓN" if prod else "TEST"}</span>',
                       unsafe_allow_html=True)
        c_sheet.link_button("Sheet ↗", cfg["sheet_url"] or SHEET_URL_DEFAULT, type="tertiary", use_container_width=True,
                            help="Abre el Google Sheet (ALLOCATIONS y COLA) en otra pestaña")
        if c_user.button(f"{cfg['nombre'] or 'Usuario'}  ⚙", key="user_btn", type="tertiary",
                         use_container_width=True, help="Configuración"):
            dialogo_configuracion()
        with st.container(key="badge_cola"):
            _badge_cola()
    # primera vez en esta PC: abre la configuración una sola vez
    if not (cfg["nombre"] and cfg["tp_usuario"]) and not st.session_state.get("_cfg_visto"):
        st.session_state["_cfg_visto"] = True
        dialogo_configuracion()


def render_pasos(paso, hotel):
    n = len(st.session_state.get("sel_fechas", []))
    def item(num, texto, estado):
        marca = "✓" if estado == "ok" else num
        return f'<div class="p {estado}"><span class="n">{marca}</span><span>{esc(texto)}</span></div>'
    partes = [
        item(1, hotel.nombre if (paso > 1 and hotel) else "Hotel", "ok" if paso > 1 else "act"),
        item(2, f"{n} fechas" if paso > 2 else "Fechas y alcance", "ok" if paso > 2 else ("act" if paso == 2 else "")),
        item(3, "Revisar y enviar", "act" if paso == 3 else ""),
    ]
    st.markdown('<div class="pasos">' + '<div class="linea"></div>'.join(partes) + "</div>",
                unsafe_allow_html=True)


# ── Paso 1: hotel ─────────────────────────────────────────────────────────

def _etiqueta_hotel(h):
    """(etiqueta, clase, texto secundario) según cómo responde el registro."""
    n = len(h.allocations)
    cod = f"{h.codigo} · {n} allocation{'s' if n != 1 else ''}"
    if not h.procesable:
        return "Falta el código", "ambar", "No se puede continuar con ese hotel"
    if all(a.vacia for a in h.allocations):
        extra = " · tarifa en todas las habitaciones" if any(a.tarifas.strip().upper() == "TODAS" for a in h.allocations) else ""
        return "Allocation vacía", "gris", f"Figura solo con su nombre{extra}"
    return "Tiene allocation", "verde", cod


def _ficha_html(hotel):
    n_con = sum(1 for a in hotel.allocations if not a.vacia)
    titulo = f"Habitaciones con allocation ({n_con})" if n_con else "Allocation vacía (solo se cierran tarifas)"
    out = [f'<div class="etiqueta-seccion">Ficha del registro</div>'
           f'<div class="ficha-cab"><div class="nom">{esc(hotel.nombre)}</div>'
           f'<div class="cod">{esc(hotel.codigo or "sin código")}</div></div>'
           f'<div style="font-weight:600;margin:.6rem 0">{esc(titulo)}</div>']
    for a in hotel.allocations:
        cab = "Allocation vacía" if a.vacia else _habitacion_txt(a)
        out.append(
            f'<div class="mini"><div class="t">{esc(cab)}</div>'
            f'<div class="m">{esc(a.descripcion or a.codigo)}</div>'
            f'<div>Cierra tarifa: {"SI" if a.cierra_tarifa else "NO"}'
            + (f' · tarifas a cerrar: {esc(_tarifa_txt(a))}' if a.cierra_tarifa else "") + '</div>'
            f'<div>Vigente hasta: {esc(_vigente_txt(a))}</div></div>')
    return "".join(out)


def render_hotel():
    reg = _cargar_registro()
    col_izq, col_der = st.columns([5, 6], gap="large")
    resultados = []
    with col_izq:
        with card("busqueda"):
            st.markdown("**Hotel**")
            consulta = st.text_input("Hotel", key="consulta", placeholder="Nombre o código",
                                     label_visibility="collapsed", icon=":material/search:")
            st.markdown('<div class="ayuda">Busca por nombre o código en la hoja ALLOCATIONS del registro. '
                        'No consulta Tourplan.</div>', unsafe_allow_html=True)
            if st.button("🔄 Recargar registro", key="recargar", type="tertiary",
                         help="Vuelve a leer la hoja ALLOCATIONS del Sheet."):
                _cargar_registro(forzar=True)
                st.rerun()
        if reg["error"]:
            st.error(f"No pude leer el registro: {reg['error']}")
            return
        dups = registro.duplicados(reg["allocs"])
        if dups:
            st.warning("Hay allocations repetidas en el registro (mismo hotel y código): "
                       + ", ".join(f"{h} / {c}" for h, c in dups))
        if not consulta.strip():
            st.markdown(f'<div class="ayuda">{len(reg["hoteles"])} hoteles en el registro. '
                        'Escribí un nombre o código para buscar.</div>', unsafe_allow_html=True)
        else:
            resultados = registro.buscar(reg["hoteles"], consulta)
            if not resultados:
                st.markdown(
                    '<div class="noreg"><b>No está en el registro</b>Se entiende que no tiene allocation ni '
                    'cierra tarifa convenio. Ante la duda, verificalo en Tourplan y agregalo a la hoja '
                    'ALLOCATIONS.</div>', unsafe_allow_html=True)
            else:
                claves = [_clave_hotel(h) for h in resultados]
                sel = st.session_state.get("hotel_sel")
                if sel not in claves:
                    sel = claves[0]
                    st.session_state["hotel_sel"] = sel
                st.markdown('<div class="etiqueta-seccion" style="margin-top:.4rem">Resultados</div>',
                            unsafe_allow_html=True)
                for i, h in enumerate(resultados):
                    texto, clase, sec = _etiqueta_hotel(h)
                    with st.container(key=f"res_{i}"):
                        st.markdown(
                            f'<div class="res{" sel" if _clave_hotel(h) == sel else ""}"><div>'
                            f'<div class="nom">{esc(h.nombre)}</div><div class="met mono">{esc(sec)}</div></div>'
                            f'<span class="tag {clase}">{texto}</span></div>', unsafe_allow_html=True)
                        st.button("Elegir", key=f"elegir_{i}", on_click=_elegir_hotel, args=(_clave_hotel(h),))
    with col_der:
        with card("ficha"):
            hotel = next((h for h in resultados if _clave_hotel(h) == st.session_state.get("hotel_sel")), None)
            if hotel is None:
                st.markdown('<div class="etiqueta-seccion">Ficha del registro</div>'
                            '<div class="ayuda" style="margin-top:.6rem">Buscá un hotel y elegilo para ver '
                            'sus allocations.</div>', unsafe_allow_html=True)
            else:
                st.markdown(_ficha_html(hotel), unsafe_allow_html=True)
                if not hotel.procesable:
                    st.error("Este hotel no tiene código de supplier en el registro: no se puede continuar. "
                             "Completá la columna «Código hotel» en el Sheet y recargá.")
            st.markdown('<div style="height:2rem"></div>', unsafe_allow_html=True)
            _, c_btn = st.columns([2, 1.3])
            c_btn.button("Continuar a fechas", type="primary", use_container_width=True,
                         disabled=hotel is None or not hotel.procesable, key="continuar_fechas",
                         on_click=_continuar_a_fechas if hotel else None,
                         args=(_clave_hotel(hotel), hotel) if hotel else None)


# ── Paso 2: fechas y alcance ──────────────────────────────────────────────

def _elegidas(hotel):
    return [a for i, a in enumerate(hotel.allocations) if st.session_state.get(f"chk_{i}")]


def render_fechas():
    hotel = _hotel_elegido()
    if hotel is None:
        _ir_paso(1)
        st.rerun()
    # Un cambio hecho desde el calendario se aplica al campo de texto ANTES de
    # crearlo (Streamlit no deja escribir un widget ya instanciado en esta corrida).
    if "_nuevo_texto" in st.session_state:
        st.session_state["texto_fechas"] = st.session_state.pop("_nuevo_texto")
    st.session_state.setdefault("sel_fechas", [])
    elegidas = _elegidas(hotel)
    sel = st.session_state["sel_fechas"]
    avisos = st.session_state.get("avisos_texto")
    n_alloc = len(hotel.allocations)

    col_izq, col_der = st.columns([2.4, 1], gap="large")
    with col_izq:
        with card("fechas"):
            st.markdown("**Escribir fechas**")
            if avisos and avisos.errores:
                st.markdown("<style>.st-key-texto_fechas input{border-color:#c0392b !important}</style>",
                            unsafe_allow_html=True)
            c_txt, c_n = st.columns([4, 1.3])
            with c_txt:
                st.text_input("Fechas", key="texto_fechas", on_change=_texto_cambio,
                              placeholder="20-23/10, 5/11, 18-19/11", label_visibility="collapsed")
            c_n.markdown(f'<div class="badge-verde">{len(sel)} fecha{"s" if len(sel) != 1 else ""} '
                         f'marcada{"s" if len(sel) != 1 else ""}</div>', unsafe_allow_html=True)
            st.markdown('<div class="ayuda">Atajos: <code>20-23/10</code> rango, <code>5/11</code> día suelto, '
                        'separados por coma. El texto marca el calendario y el calendario completa el texto.</div>',
                        unsafe_allow_html=True)
            if avisos:
                if avisos.errores:
                    st.error("No entendí: " + ", ".join(avisos.errores))
                if avisos.descartadas_pasadas:
                    st.warning(f"Se descartaron {len(avisos.descartadas_pasadas)} fecha(s) pasada(s) "
                               f"(hoy cuenta como vigente): {', '.join(fmt_rangos(avisos.descartadas_pasadas))}")
                if avisos.rechazadas_lejanas:
                    st.warning(f"Se rechazaron {len(avisos.rechazadas_lejanas)} fecha(s) a más de 2 años de hoy: "
                               f"{', '.join(fmt_rangos(avisos.rechazadas_lejanas))}")
            st.divider()
            tarde = sorted({f.isoformat() for a in elegidas if a.vigente_hasta and not a.vacia
                            for f in sel if f > a.vigente_hasta})
            val = _calendario(
                seleccion=[f.isoformat() for f in sel], hoy=hoy().isoformat(),
                tope=fch.limite_futuro(hoy()).isoformat(), tarde=tarde, key="calendario", default=None)
            if val is not None and val != st.session_state.get("cal_last"):
                st.session_state["cal_last"] = val
                nuevas = [date.fromisoformat(s) for s in val["sel"]]
                st.session_state["sel_fechas"] = fch.clasificar(nuevas, hoy())[0]
                st.session_state["_nuevo_texto"] = fch.a_atajos(st.session_state["sel_fechas"], hoy())
                st.session_state.pop("avisos_texto", None)
                st.rerun()

    with col_der:
        checked_css = []
        with card("todas"):
            st.markdown("**Habitaciones a cerrar**")
            st.checkbox(f"**Todas las habitaciones linkeadas ({n_alloc})**", key="chk_todas",
                        on_change=_on_todas, args=(n_alloc,))
            st.markdown(f'<div class="ayuda" style="margin-top:-.4rem">Las mismas fechas para '
                        f'{"las dos" if n_alloc == 2 else "todas"}. Se carga una sola vez.</div>',
                        unsafe_allow_html=True)
        if st.session_state.get("chk_todas"):
            checked_css.append(".st-key-card_todas{border:2px solid #1d5bbf !important;background:#eef3fc !important}")
        for i, a in enumerate(hotel.allocations):
            with card(f"alloc_{i}"):
                c_chk, c_txt = st.columns([1, 9])
                c_chk.checkbox(a.codigo, key=f"chk_{i}", label_visibility="collapsed",
                               on_change=_on_alloc, args=(n_alloc,))
                c_txt.markdown(
                    f'<div class="alloc-txt"><div class="t">{esc(a.descripcion or a.codigo)}</div>'
                    f'<div class="m mono">{esc(a.codigo)} · {esc(_habitacion_txt(a) if not a.vacia else "allocation vacía")}'
                    f' · tarifa: {esc(_tarifa_txt(a))}</div>'
                    f'<div class="m">Vigente hasta {esc(_vigente_txt(a))}</div></div>', unsafe_allow_html=True)
        if checked_css:
            st.markdown(f"<style>{''.join(checked_css)}</style>", unsafe_allow_html=True)
        st.markdown(
            '<div class="ayuda">Destildá las que no quieras cargar. Si el hotel tiene una sola allocation, '
            'viene preseleccionada. La descripción de cada allocation viene del registro y suele traer '
            'indicaciones para cerrarla. Las fechas posteriores a «Vigente hasta» se informan: en allocation '
            'no se tocan; en tarifas se cierran, salvo que la allocation sea HG (descripción que empieza con «HG»).</div>', unsafe_allow_html=True)
        por_definir = _por_definir(elegidas)
        if por_definir:
            st.error("No se puede continuar: " + ", ".join(a.codigo for a in por_definir)
                     + " cierra tarifa pero falta definir qué habitaciones («Tarifas a cerrar» vacío, u OTRO sin «Habitaciones a cerrar»). "
                     "Completá el registro y recargá.")
        habs_ok = True
        if _usa_elegir(elegidas):
            catalogo = _habitaciones_catalogo(hotel)
            with card("habs_elegir"):
                st.markdown("**Habitaciones para tarifas**")
                if not catalogo:
                    habs_ok = False
                    err = st.session_state.get("registro", {}).get("hab_error")
                    st.error("No hay habitaciones de este hotel en la pestaña HABITACIONES"
                             + (f" ({err})" if err else "") + ". Cargalas (Código hotel, Habitación (código), Nombre) y recargá.")
                else:
                    n_h = len(catalogo)
                    st.session_state.setdefault("hab_todas", True)
                    for j in range(n_h):
                        st.session_state.setdefault(f"hab_{j}", True)
                    st.checkbox(f"**Todas ({n_h})**", key="hab_todas", on_change=_on_hab_todas, args=(n_h,))
                    for j, h in enumerate(catalogo):
                        st.checkbox(f"{h.nombre or h.codigo}  ·  {h.codigo}" if h.nombre else h.codigo, key=f"hab_{j}",
                                    on_change=_on_hab, args=(n_h,))
                    habs_ok = bool(_habitaciones_marcadas(hotel))
                    if not habs_ok:
                        st.markdown('<div class="ayuda">Elegí al menos una habitación.</div>', unsafe_allow_html=True)
        with card("origen"):
            st.markdown("**Origen (opcional)**")
            st.text_input("Origen", key="origen", placeholder="Asunto o remitente del mail",
                          label_visibility="collapsed")
            st.markdown('<div class="ayuda">Queda en la cola para poder volver al mail.</div>',
                        unsafe_allow_html=True)
        puede = bool(sel) and bool(elegidas) and not por_definir and habs_ok
        c_vol, c_cont = st.columns(2)
        c_vol.button("Volver", key="vol_1", use_container_width=True, on_click=_ir_paso, args=(1,))
        c_cont.button("Continuar", key="cont_3", type="primary", use_container_width=True,
                      disabled=not puede, on_click=_ir_paso, args=(3,))
        if not puede and not por_definir and habs_ok:
            st.markdown('<div class="ayuda">Elegí al menos una fecha y una habitación para continuar.</div>',
                        unsafe_allow_html=True)


# ── Paso 3: revisar y enviar ──────────────────────────────────────────────

def _paso_allocation_html(elegidas):
    vacias = [a for a in elegidas if a.vacia]
    if len(vacias) == len(elegidas):
        return ("<b>Allocation.</b> Las allocations elegidas están vacías: no hay nada que cerrar en allocation, "
                "solo tarifas.")
    txt = ("<b>Allocation.</b> Por cada fecha lee Used. Con Used en cero pone Max en 0. Con Used mayor a cero "
           "iguala Max a Used (aunque Max sea menor) y pone Release en 9999. Se repite en cada allocation "
           "elegida. Las fechas ya cerradas se saltean y nunca se reabre. Una fecha sin fila en la allocation deja "
           "el pedido en ERROR (salvo las posteriores a «Vigente hasta», que solo se informan).")
    if vacias:
        txt += f" {esc(', '.join(a.codigo for a in vacias))} está vacía y se saltea en allocation."
    return txt


def _paso_tarifa_html(elegidas):
    con = [a for a in elegidas if a.cierra_tarifa]
    if not con:
        return "<b>Tarifa convenio.</b> No cierra tarifa."
    alcance = []
    for a in con:
        t = a.tarifas.strip().upper()
        if t == "LINKEADA":
            alcance.append("la habitación linkeada de cada allocation")
        elif t == "TODAS":
            alcance.append("todas las habitaciones HT del hotel, excepto " + " y ".join(sorted(EXCLUDED_OPTIONS)))
        elif t == "ELEGIR":
            alcance.append("las habitaciones elegidas para este pedido")
        else:
            alcance.append("las habitaciones " + (a.habitaciones_a_cerrar if t == "OTRO" else a.tarifas))
    unicos = list(dict.fromkeys(alcance))
    return ("<b>Tarifa convenio.</b> Cierra la tarifa de " + esc(" y de ".join(unicos)) + ", con un período por "
            "rango y la tarifa en 0. Status Manual para TR, ND y EM, y Closed para el resto (Confirmed, Provisional y "
            "Terminal se tratan igual). Lo que ya está cerrado se saltea, un período en Closed nunca pasa "
            "a Manual y al price code FX nunca se le cambia la tarifa ni el status (sí puede cortarse). Si el período "
            "tiene varios rate sets, cada uno se procesa y todos quedan en el mismo status. Si la allocation es HG, "
            "las tarifas se cierran solo hasta «Vigente hasta». Una fecha sin período dentro de la vigencia de la "
            "tarifa deja el pedido en ERROR; una posterior al último período solo se informa.")


def render_revisar():
    hotel = _hotel_elegido()
    sel = st.session_state.get("sel_fechas", [])
    elegidas = _elegidas(hotel) if hotel else []
    if hotel is None or not sel or not elegidas:
        _ir_paso(1 if hotel is None else 2)
        st.rerun()
    todas = len(elegidas) == len(hotel.allocations)
    cods = [a.codigo for a in elegidas]
    cfg = user_config.cargar()
    nombre = cfg["nombre"] or cfg["tp_usuario"]
    origen = st.session_state.get("origen", "")
    rangos = fch.agrupar_rangos(sel)
    habs_elegidas = _habitaciones_marcadas(hotel) if _usa_elegir(elegidas) else []
    if _usa_elegir(elegidas) and not habs_elegidas:
        _ir_paso(2)
        st.rerun()
    nombres_hab = {h.codigo: h.nombre for h in _habitaciones_catalogo(hotel)}
    habs_tarifa_txt = ", ".join(f"{nombres_hab.get(c) or c} ({c})" if nombres_hab.get(c) else c for c in habs_elegidas)

    col_izq, col_der = st.columns([2.4, 1], gap="large")
    with col_izq:
        with card("resumen"):
            st.markdown('<div class="etiqueta-seccion">Resumen del pedido</div>', unsafe_allow_html=True)
            nombres = [_habitacion_txt(a) if not a.vacia else a.codigo for a in elegidas]
            habs = ", ".join(_codigos_habitaciones(elegidas)) if todas else ", ".join(nombres)
            chips = "".join(
                f'<span class="rango">{a:%d/%m} al {b:%d/%m}</span>' if a != b else f'<span class="rango">{a:%d/%m}</span>'
                for a, b in rangos)
            st.markdown(
                '<div class="resumen">'
                f'<div class="k">Hotel</div><div><b>{esc(hotel.nombre)}</b> <span class="mono ayuda">{esc(hotel.codigo)}</span></div>'
                f'<div class="k">Habitaciones</div><div>{esc(habs)}</div>'
                + (f'<div class="k">Tarifas en</div><div>{esc(habs_tarifa_txt)}</div>' if habs_tarifa_txt else "") +
                f'<div class="k">Fechas a cerrar</div><div>{chips}<span class="ayuda">{len(rangos)} '
                f'rango{"s" if len(rangos) != 1 else ""} · {len(sel)} fecha{"s" if len(sel) != 1 else ""}</span></div>'
                f'<div class="k">Origen</div><div>{esc(origen) if origen else "<span class=ayuda>—</span>"}</div>'
                '</div>', unsafe_allow_html=True)
            for a in elegidas:
                if a.vigente_hasta and not a.vacia:
                    despues = [f for f in sel if f > a.vigente_hasta]
                    if despues:
                        st.markdown(
                            f'<div class="aviso-ambar">{esc(a.codigo)}: {len(despues)} fecha(s) posteriores a la '
                            f'vigencia ({fmt_fecha(a.vigente_hasta)}): en allocation no se tocan'
                            f'{", en tarifas se cierran (salvo que la allocation sea HG)" if a.cierra_tarifa else ""}.</div>',
                            unsafe_allow_html=True)
            st.divider()
            st.markdown("**Qué va a hacer el script**")
            for n, txt in enumerate([_paso_allocation_html(elegidas), _paso_tarifa_html(elegidas)], start=1):
                st.markdown(f'<div class="paso-n"><div class="num">{n}</div><div>{txt}</div></div>',
                            unsafe_allow_html=True)

    with col_der:
        prod = cfg["entorno"] == "produccion"
        with card("entorno"):
            st.markdown("**Se ejecuta en Tourplan**")
            st.markdown(f'<div class="ayuda">Entorno: <b>{"PRODUCCIÓN" if prod else "Test"}</b>. El script cierra las '
                        'fechas y escribe en Tourplan (no permite deshacer fácilmente; nunca reabre una fecha).</div>',
                        unsafe_allow_html=True)
        st.markdown('<div class="aviso-ambar">Hoy cuenta como fecha vigente. Las fechas anteriores a hoy se '
                    'descartan antes de enviar.</div>', unsafe_allow_html=True)
        if not nombre:
            st.warning("Cargá tu nombre en la Configuración (arriba a la derecha) para que figure en «Cargado por».")
        st.markdown('<div style="height:1.5rem"></div>', unsafe_allow_html=True)
        c_vol, c_cola = st.columns(2)
        c_vol.button("Volver", key="vol_2", use_container_width=True, on_click=_ir_paso, args=(2,))
        enviar = c_cola.button("Enviar a la cola", key="enviar_cola", use_container_width=True,
                               disabled=not nombre)
        lista, motivo = _config_lista(cfg)
        bloqueo_prod = prod and not cfg["produccion_confirmada"]
        if bloqueo_prod:
            motivo = "Escribir en Producción requiere autorización explícita en la Configuración."
        ejecutar = st.button("Enviar y ejecutar", key="enviar_ejecutar", type="primary", use_container_width=True,
                             disabled=not lista or bloqueo_prod or _estado_ejecucion()["running"],
                             help=motivo or "Escribe el pedido y lo ejecuta ahora en esta PC.")
        enviar_otro = st.button("Enviar a la cola y cargar otro del mismo hotel", key="enviar_otro",
                                use_container_width=True, disabled=not nombre,
                                help="Escribe este pedido en la cola y vuelve a elegir habitaciones y fechas "
                                     "del mismo hotel, sin buscarlo de nuevo.")

    if enviar or ejecutar or enviar_otro:
        try:
            valores = cola.armar_pedido(
                codigo_hotel=hotel.codigo, allocations=cods, todas=todas, fechas=sel,
                cargado_por=nombre, modo=MODO_APLICAR, origen=origen, habitaciones=habs_elegidas)
            with st.spinner("Escribiendo en la cola..."):
                fila = cola.enviar_pedido(_conectar(HOJA_COLA), valores)
        except Exception as e:
            st.error(f"No se pudo enviar el pedido: {e}")
            return
        st.session_state["cola_ts"] = 0       # que el globito de «Cola» cuente el pedido recién enviado
        _resetear_pedido()
        st.session_state.pop("cola_datos", None)
        if enviar_otro:
            # Mismo hotel: se conserva el hotel y el origen; habitaciones y fechas vuelven a elegirse.
            st.session_state["origen"] = origen
            st.session_state["chk_todas"] = False
            for i in range(len(hotel.allocations)):
                st.session_state[f"chk_{i}"] = False
            st.session_state["hab_todas"] = False
            for j in range(len(_habitaciones_catalogo(hotel))):
                st.session_state[f"hab_{j}"] = False
            st.session_state["aviso"] = (f"Pedido {valores[cola.C_ID]} enviado a la cola (fila {fila}). "
                                         f"Podés cargar otro cierre de {hotel.nombre}.")
            _ir_paso(2)
            st.rerun()
        for k in ("hotel_clave", "hotel_sel"):
            st.session_state.pop(k, None)
        st.session_state["consulta"] = ""
        if ejecutar:
            st.session_state["_lanzar"] = valores[cola.C_ID]
            _set_vista("cola")
        else:
            st.session_state["aviso"] = f"Pedido {valores[cola.C_ID]} enviado a la cola (fila {fila})."
            _ir_paso(1)
        st.rerun()


# ── Cola ──────────────────────────────────────────────────────────────────

def _nombre_hotel(codigo):
    """Nombre del hotel según el registro (la hoja COLA ya no trae esa columna)."""
    for h in st.session_state.get("registro", {}).get("hoteles", []):
        if h.codigo and h.codigo.upper() == (codigo or "").upper():
            return h.nombre
    return codigo


def _codigos_habitaciones(elegidas):
    """Código (product code) de la habitación de cada allocation, sin repetir; sin habitación, el de la allocation."""
    return list(dict.fromkeys(a.habitacion.strip() if not a.vacia else a.codigo for a in elegidas))


def _habitaciones_cola(p):
    """Traduce los códigos de allocation de la COLA a la habitación (según ALLOCATIONS)."""
    del_hotel = [a for a in st.session_state.get("registro", {}).get("allocs", [])
                 if a.codigo_hotel.upper() == (p["hotel_codigo"] or "").upper()]
    if not del_hotel:
        return p["allocations"], []
    elegidas, faltan = registro.resolver_allocations(p["allocations"], del_hotel)
    if p.get("habitaciones"):      # pedido con habitaciones elegidas (ELEGIR): se muestran por nombre
        nombres = {h.codigo: h.nombre for h in st.session_state.get("registro", {}).get("habitaciones", [])}
        cods = [c.strip().upper() for c in p["habitaciones"].replace(";", ",").split(",") if c.strip()]
        return ", ".join(nombres.get(c) or c for c in cods), elegidas
    if registro.normalizar(p["allocations"]) == "todas":
        # en vez de «Todas (N)»: el código (product code) de la habitación de cada allocation; sin habitación, la allocation
        return ", ".join(_codigos_habitaciones(elegidas)), elegidas
    nombres = [_habitacion_txt(a) if not a.vacia else a.codigo for a in elegidas] + faltan
    return ", ".join(nombres), elegidas


def _pill(estado_crudo):
    clase = cola.clasificar_estado(estado_crudo).replace(" ", "_")
    return f'<span class="pill {esc(clase)}">{esc((estado_crudo or "PENDIENTE").strip() or "PENDIENTE")}</span>'


def _estado_corto(estado_crudo):
    """Etiqueta corta para la cola (un «ERROR: detalle» se ve como ERROR; el detalle está en Observaciones)."""
    clase = cola.clasificar_estado(estado_crudo)
    texto = clase if clase != "OTRO" else ((estado_crudo or "").strip() or "PENDIENTE")
    return f'<span class="pill {esc(clase.replace(" ", "_"))}">{esc(texto)}</span>'


def _fila_cola_html(p):
    habs, elegidas = _habitaciones_cola(p)
    registro_ok = bool(elegidas)
    na_allot = registro_ok and all(a.vacia for a in elegidas) and cola.clasificar_estado(p["est_allotment"]) == "PENDIENTE"
    na_tarifa = registro_ok and not any(a.cierra_tarifa for a in elegidas) and cola.clasificar_estado(p["est_tarifa"]) == "PENDIENTE"
    if p["tomado_por"] and p["estado"] == "EN CURSO":
        obs = f"Tomado por {p['tomado_por']}" + (" ⚠️ ¿abandonado?" if p["abandonado"] else "")
    else:
        obs = " · ".join(t for t in (p["obs_allotment"], p["obs_tarifa"]) if t)
    na = '<span class="na">no aplica</span>'
    detalle_hotel = f'{p["id"]} · {habs} · {p["cant"]} fecha(s) · {p["modo"]}'
    return (f'<tr><td class="hotel" title="{esc(detalle_hotel)}">{esc(_nombre_hotel(p["hotel_codigo"]))}</td>'
            f'<td>{na if na_allot else _estado_corto(p["est_allotment"])}</td>'
            f'<td>{na if na_tarifa else _estado_corto(p["est_tarifa"])}</td>'
            f'<td class="obs" title="{esc(obs)}">{esc(obs)}</td></tr>')


def _cola_datos(forzar=False):
    """Lee COLA como mucho cada INTERVALO_COLA segundos (el resto de las corridas reutiliza lo leído)."""
    ss = st.session_state
    if forzar or "cola_datos" not in ss or time.time() - ss.get("cola_ts", 0) >= INTERVALO_COLA:
        try:
            ss["cola_datos"] = cola.leer_cola(_conectar(HOJA_COLA), user_config.cargar()["minutos_abandono"])
            ss["cola_error"] = None
        except Exception as e:
            ss["cola_error"] = str(e)
        ss["cola_ts"] = time.time()
    return ss.get("cola_datos", [])


def _pendientes_cola():
    """Cantidad de pedidos con alguna fase PENDIENTE: los que «Ejecutar pendientes» procesaría. None si no se pudo leer."""
    pedidos = _cola_datos()
    if st.session_state.get("cola_error"):
        return None
    return sum(1 for p in pedidos
               if cola.ESTADO_PENDIENTE in (cola.clasificar_estado(p["est_allotment"]),
                                            cola.clasificar_estado(p["est_tarifa"])))


def _badge_cola():
    """Globito con la cantidad de pedidos pendientes en la pestaña «Cola» (se actualiza solo): para acordarse de
    ejecutar cuando se hacen varias cargas durante el día. Se refresca cada INTERVALO_COLA s en la vista Cola y
    más espaciado en las demás: menos refrescos parciales = menos chances de que uno pise un cambio de vista."""
    en_cola = st.session_state.get("vista") == "cola"

    @st.fragment(run_every=INTERVALO_COLA if en_cola else INTERVALO_BADGE_FUERA)
    def _fragment():
        _dibujar_badge_cola()
    _fragment()


def _dibujar_badge_cola():
    n = _pendientes_cola()
    if not n:
        return
    st.markdown(
        "<style>.st-key-tab_cola button [data-testid='stMarkdownContainer'] p::after {"
        f"content:'{int(n)}'; display:inline-block; margin-left:.5rem; min-width:1.35rem; height:1.35rem; "
        "line-height:1.35rem; padding:0 .35rem; border-radius:999px; background:#d97706; color:#fff; "
        "font-size:.76rem; font-weight:700; text-align:center; vertical-align:middle; }</style>",
        unsafe_allow_html=True)


@st.fragment(run_every=INTERVALO_COLA)
def _tabla_cola():
    pedidos = _cola_datos()
    if st.session_state.get("cola_error"):
        st.error(f"No pude leer la cola: {st.session_state['cola_error']}")
        return
    filtro = st.session_state.get("filtro_cola") or "Todos"
    if filtro == "Pendientes":
        pedidos = [p for p in pedidos if p["estado"] == "PENDIENTE"]
    elif filtro == "Con error":
        pedidos = [p for p in pedidos if p["estado"] == "ERROR"]
    total = len(pedidos)
    if not st.session_state.get("cola_ver_todos"):
        pedidos = pedidos[:CANT_COLA]
    with st.container(key="cola_tabla"):
        if not pedidos:
            st.markdown('<div class="ayuda" style="padding:1rem">No hay pedidos para mostrar.</div>',
                        unsafe_allow_html=True)
        else:
            st.markdown(
                '<table class="cola"><colgroup><col style="width:30%"><col style="width:14%"><col style="width:14%">'
                '<col style="width:42%"></colgroup><thead><tr><th>Hotel</th><th>Allocation</th><th>Tarifa</th>'
                '<th>Observaciones</th></tr></thead><tbody>'
                + "".join(_fila_cola_html(p) for p in pedidos) + "</tbody></table>", unsafe_allow_html=True)
    if total > CANT_COLA:
        st.toggle(f"Ver los {total} pedidos (ahora: los últimos {CANT_COLA})", key="cola_ver_todos")


def render_cola():
    _cargar_registro()
    state = _estado_ejecucion()
    corriendo = state["running"]
    c_tit, c_fil, c_ref, c_ej, c_ab = st.columns([3.2, 3, 0.7, 1.7, 1.3])
    c_tit.markdown('<div style="font-size:1.7rem;font-weight:600">Cola de pedidos</div>'
                   '<div class="ayuda">Esta vista lee la pestaña COLA del Sheet.</div>', unsafe_allow_html=True)
    with c_fil:
        st.segmented_control("Filtro", ["Todos", "Pendientes", "Con error"], default="Todos",
                             required=True, key="filtro_cola", label_visibility="collapsed")
    if c_ref.button("🔄", key="refrescar_cola", help="Leer la cola ahora"):
        _cola_datos(forzar=True)
    cfg = user_config.cargar()
    lista, motivo = _config_lista(cfg)
    if c_ej.button("Ejecutar pendientes", type="primary", use_container_width=True, key="ejecutar_pendientes",
                   disabled=corriendo or not lista,
                   help=motivo or "Procesa los pedidos PENDIENTE según el MODO de cada fila (las cargadas a mano con MODO lectura solo dejan el plan en observaciones)."):
        lanzar_runner()
        st.rerun()
    if c_ab.button("⏹ Abortar", key="abortar", use_container_width=True,
                   disabled=not corriendo or state["abort_requested"],
                   help="Corta al terminar el paso en curso, hace logout de Tourplan y deja lo que no se procesó en PENDIENTE para retomar."):
        state["abort_requested"] = True
        try:
            state["stop_file"].touch()
        except Exception:
            pass
    if st.session_state.get("_lanzar") and not corriendo:        # viene de «Enviar y ejecutar»
        lanzar_runner(solo_pedido=st.session_state.pop("_lanzar"))
        st.rerun()
    if not lista:
        st.caption(motivo)
    avisos = st.container()                                      # avisos de la ejecución (arriba, sobre las dos columnas)
    col_cola, col_cons = st.columns([3, 2], gap="medium")
    with col_cola:
        _tabla_cola()
    consola = col_cons.container(key="consola_caja")
    st.markdown('<div class="ayuda" style="margin-top:.5rem">PENDIENTE: falta ejecutar (el número junto a «Cola» cuenta los '
                'pedidos con alguna fase pendiente) · EN CURSO: lo ejecuta una PC · SALTEADO: ya estaba cerrado · NO APLICA: '
                'la fase no corresponde · ERROR: pasá el mouse por Observaciones («Qué hacer»). El script no frena el lote por '
                f'un error puntual y se puede retomar. La vista se actualiza sola cada {INTERVALO_COLA} segundos.</div>',
                unsafe_allow_html=True)
    render_ejecucion(avisos, consola)


# ── Ejecución del runner (proceso hijo) ──────────────────────────────────

def _leer_proceso(proc, state):
    """Hilo aparte: lee el stdout del subproceso sin bloquear a Streamlit."""
    for line in proc.stdout:
        state["log_lines"].append(line)
    proc.wait()
    state["returncode"] = proc.returncode
    state["finished"] = True


def _config_lista(cfg):
    """(ok, motivo): lo mínimo para poder ejecutar."""
    if not (cfg["tp_usuario"] and cfg["tp_password"] and cfg["sheet_url"]):
        return False, "Completá usuario/password de Tourplan y URL del Sheet en la Configuración (arriba a la derecha)."
    if not cfg["nombre"]:
        return False, "Cargá tu nombre en la Configuración: queda en «Tomado por»."
    return True, ""


def _estado_ejecucion():
    return st.session_state.setdefault("_ejecucion", {
        "running": False, "finished": False, "log_lines": [], "returncode": None,
        "proc": None, "stop_file": None, "abort_requested": False})


def lanzar_runner(solo_pedido=None):
    """Lanza runner.py como proceso hijo (igual que Drive-TP-NX-App). Usa el MODO de cada fila de
    la cola; si se indica solo_pedido, procesa únicamente ese. Escribir en Producción solo si la
    Configuración lo autoriza explícitamente."""
    cfg = user_config.cargar()
    state = _estado_ejecucion()
    st.session_state.pop("_fin_corrida", None)
    base_url = URLS_ENTORNO[cfg["entorno"]]
    run_dir = LOGS_DIR / datetime.now().strftime("%Y%m%d_%H%M%S")
    (run_dir / "screenshots").mkdir(parents=True)
    _escribir_json(run_dir / "estado.json", {"inicio": time.time(), "usuario": cfg["nombre"], "entorno": cfg["entorno"]})
    stop_file = run_dir / "ABORTAR.flag"
    env = os.environ.copy()
    env.update({
        "TOURPLAN_USERNAME": cfg["tp_usuario"], "TOURPLAN_PASSWORD": cfg["tp_password"],
        "TOURPLAN_BASE_URL": base_url, "TOURPLAN_SHEET_URL": cfg["sheet_url"],
        "TOURPLAN_CREDENTIALS_PATH": user_config.CREDENTIALS_PATH,
        "TOURPLAN_TOKEN_PATH": user_config.TOKEN_PATH,
        "TOURPLAN_HEADLESS": "1" if cfg["headless"] else "0",
        "TOURPLAN_VELOCIDAD": "1.5" if base_url == URL_PRODUCCION else "1.0",
        "TOURPLAN_SS_DIR": str(run_dir / "screenshots"), "TOURPLAN_STOP_FILE": str(stop_file),
        "TOURPLAN_QUIEN": cfg["nombre"],
        "TOURPLAN_RUN_DIR": str(run_dir), "TOURPLAN_SONIDO": "1" if cfg["sonido"] else "0",
        "TOURPLAN_PERMITIR_PRODUCCION": "1" if (base_url == URL_PRODUCCION and cfg["produccion_confirmada"]) else "0",
        "TOURPLAN_SOLO_PEDIDO": solo_pedido or "",
        "PYTHONPATH": str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
        "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})
    env.pop("TOURPLAN_MODO", None)
    proc = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "runner.py")], cwd=str(REPO_ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
        errors="replace", bufsize=1)
    state.update({"running": True, "finished": False, "log_lines": [], "returncode": None,
                  "proc": proc, "stop_file": stop_file, "abort_requested": False, "run_dir": run_dir})
    threading.Thread(target=_leer_proceso, args=(proc, state), daemon=True).start()


def render_ejecucion(avisos, consola):
    """Avance de la ejecución: avisos arriba (en `avisos`), log del proceso en la consola (`consola`).
    Mientras corre, cada bloque se refresca solo con un fragment (run_every=1) en vez de un sleep + rerun del script
    entero: así un clic en otra vista no corta un bucle a medias ni deja restos de la vista anterior."""
    state = _estado_ejecucion()
    run_every = 1 if state["running"] else None

    @st.fragment(run_every=run_every)
    def _frag_consola():
        if state["log_lines"]:
            texto = "".join(state["log_lines"][-300:])
            st.html(f'<div class="consola"><pre>{esc(texto)}</pre></div>')
        else:
            st.html('<div class="consola"><pre class="vacia">Consola: acá se ve el avance cuando se ejecuta '
                    'un pedido.</pre></div>')

    @st.fragment(run_every=run_every)
    def _frag_avisos():
        if state["running"] and state["finished"]:
            state["running"] = False
            st.session_state["cola_ts"] = 0  # releer la cola con lo que dejó el runner
            st.session_state["_fin_corrida"] = state["returncode"]
            st.rerun()                        # rerun completo: refresca botones, tabla y consola
        if state["running"]:
            if state["abort_requested"]:
                st.warning("⏸️ Abortando: termina el paso en curso, hace logout y corta.")
            _render_espera_licencia(state.get("run_dir"))
        elif "_fin_corrida" in st.session_state:
            rc = st.session_state["_fin_corrida"]
            if rc == 0:
                st.success("La corrida terminó. Revisá los estados y las observaciones de la cola: puede haber pedidos con ERROR.")
            elif rc == ABORT_EXIT_CODE:
                st.info("⏸️ Abortado. Lo que quedó sin procesar sigue PENDIENTE.")
            elif rc == LICENCIAS_EXIT_CODE:
                st.error("Licencias agotadas: Tourplan no tuvo licencias libres tras los reintentos. No se procesó nada: "
                         "los pedidos siguen PENDIENTE; volvé a ejecutarlos más tarde.")
            else:
                st.error(f"El proceso terminó con error (código {rc}). Revisá el log en la vista Historial.")

    with consola:
        _frag_consola()
    with avisos:
        _frag_avisos()


# ── Estado de las corridas (estado.json) e Historial ──────────────────────

LICENCIAS_EXIT_CODE = 76     # igual que runner.LICENCIAS_EXIT_CODE (el runner importa selenium: la app no lo importa)


def _escribir_json(ruta, datos):
    try:
        Path(ruta).write_text(json.dumps(datos), encoding="utf-8")
    except OSError:
        pass


def _leer_json(ruta):
    try:
        return json.loads(Path(ruta).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _corridas_en_disco():
    """Carpetas de corrida, de la más reciente a la más vieja."""
    if not LOGS_DIR.is_dir():
        return []
    return sorted((d for d in LOGS_DIR.iterdir() if d.is_dir() and (d / "estado.json").exists()),
                  key=lambda d: d.name, reverse=True)


def _en_curso(estado):
    return not estado.get("finalizada") and time.time() - estado.get("latido", estado.get("inicio", 0)) < LATIDO_MAX


def _limpiar_corridas_viejas():
    """Se conservan las últimas GUARDAR_CORRIDAS corridas (las que siguen en curso no se tocan)."""
    for i, run_dir in enumerate(_corridas_en_disco()):
        if i >= GUARDAR_CORRIDAS and not _en_curso(_leer_json(run_dir / "estado.json") or {}):
            shutil.rmtree(run_dir, ignore_errors=True)


def _etiqueta_estado(estado):
    if estado.get("finalizada"):
        if estado.get("estado_final") == "ok":
            return "Con errores" if (estado.get("resumen") or {}).get("error") else "OK"
        return {"abortada": "Abortada", "sin_licencias": "Licencias agotadas"}.get(estado.get("estado_final"), "Error")
    return "En curso" if _en_curso(estado) else "Interrumpida"


def _duracion(segundos):
    m, s = divmod(int(max(0, segundos)), 60)
    return f"{m} min {s:02d} s" if m else f"{s} s"


def _render_espera_licencia(run_dir):
    """Cartel con cuenta regresiva mientras el runner espera una licencia de Tourplan para reintentar el login."""
    espera = (_leer_json(Path(run_dir) / "estado.json") or {}).get("espera_licencia") if run_dir else None
    if not espera:
        return
    m, s = divmod(max(0, int(espera["hasta"] - time.time())), 60)
    st.warning(f"⏳ **Licencias agotadas** — Tourplan no tiene licencias libres. Reintento {espera['intento']}/{espera['max']} "
               f"en **{m}:{s:02d}**. Si no querés esperar, podés abortar.")


@st.dialog("Log de la corrida", width="large")
def _dialogo_log(nombre, inicio_txt):
    run_dir = LOGS_DIR / nombre
    st.caption(f"Corrida del {inicio_txt}")
    try:
        texto = (run_dir / "corrida.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        texto = ""
    st.download_button("Descargar log", data=texto, file_name=f"log_allocation_{nombre}.txt", mime="text/plain",
                       key=f"descargar_{nombre}")
    with st.container(height=420):
        st.code("\n".join(texto.splitlines()[-1000:]) or "Sin salida registrada.", language=None, wrap_lines=True)
    capturas = sorted((run_dir / "screenshots").glob("*.png")) if (run_dir / "screenshots").is_dir() else []
    st.markdown("**Capturas de errores**")
    if not capturas:
        st.caption("Esta corrida no tuvo errores con captura de pantalla.")
    for col, png in zip(st.columns(3) * len(capturas), capturas):
        col.image(str(png), caption=png.stem)


def render_historial():
    st.markdown('<div style="font-size:1.7rem;font-weight:600">Historial de corridas</div>'
                f'<div class="ayuda">Se conservan las últimas {GUARDAR_CORRIDAS} corridas de esta PC. '
                'El ícono de la última columna abre el log y las capturas de los errores.</div>', unsafe_allow_html=True)
    filas = []
    for run_dir in _corridas_en_disco():
        estado = _leer_json(run_dir / "estado.json") or {}
        inicio = estado.get("inicio", 0)
        fin = estado.get("fin") or estado.get("latido", inicio)
        r = estado.get("resumen") or {}
        filas.append((run_dir.name, time.strftime("%d/%m/%Y %H:%M", time.localtime(inicio)), [
            _duracion(fin - inicio), _etiqueta_estado(estado), str(r.get("pedidos", "—")), str(r.get("ok", "—")),
            str(r.get("error", "—")), str(r.get("omitidos", "—")), estado.get("usuario", ""),
            estado.get("entorno", "")]))
    if not filas:
        st.caption("Todavía no hay corridas registradas.")
        return
    anchos = [2.2, 1.5, 2.2, 1, 0.8, 0.8, 1.1, 1.4, 1.4, 0.7]
    titulos = ["Inicio", "Duración", "Estado", "Pedidos", "OK", "Error", "Salteadas", "Usuario", "Entorno", "Log"]
    for col, titulo in zip(st.columns(anchos), titulos):
        col.caption(titulo)
    abrir = None
    for nombre, inicio_txt, valores in filas:
        columnas = st.columns(anchos, vertical_alignment="center")
        for col, texto in zip(columnas, [inicio_txt] + valores):
            col.markdown(f"<span style='font-size:0.85rem'>{html.escape(str(texto))}</span>", unsafe_allow_html=True)
        if columnas[-1].button(":material/description:", key=f"log_{nombre}", help="Ver el log de esta corrida"):
            abrir = (nombre, inicio_txt)
    if abrir:
        _dialogo_log(*abrir)
    st.markdown('<div class="ayuda" style="margin-top:.6rem">OK / Error / Salteadas cuentan fases (allocation y tarifa) de '
                'los pedidos en modo aplicar. «Salteadas» incluye las SALTEADO y las NO APLICA.</div>',
                unsafe_allow_html=True)


# ── Programa principal ────────────────────────────────────────────────────

def main():
    st.set_page_config(page_title="Cierre de allocation — Tourplan NX", layout="wide",
                       initial_sidebar_state="collapsed")
    _inyectar_css()
    if "_logs_limpiados" not in st.session_state:
        st.session_state["_logs_limpiados"] = True
        _limpiar_corridas_viejas()
    st.session_state.setdefault("vista", "nuevo")
    st.session_state.setdefault("paso", 1)
    # mantiene vivo el estado de los widgets que no se dibujan en el paso actual
    for k in list(st.session_state):
        if k in _CLAVES_PERSISTENTES or k.startswith("chk_") or k.startswith("hab_"):
            st.session_state[k] = st.session_state[k]
    if st.session_state["vista"] != "cola":
        st.session_state.pop("_fin_corrida", None)
    render_topbar()
    with st.container(key="page"):
        if st.session_state["vista"] == "cola":
            render_cola()
        elif st.session_state["vista"] == "historial":
            render_historial()
        else:
            if st.session_state.get("aviso"):
                st.success(st.session_state.pop("aviso"))
            paso = st.session_state["paso"]
            if paso > 1 and _hotel_elegido() is None:
                paso = st.session_state["paso"] = 1
            render_pasos(paso, _hotel_elegido())
            {1: render_hotel, 2: render_fechas, 3: render_revisar}[paso]()


if __name__ == "__main__":
    main()

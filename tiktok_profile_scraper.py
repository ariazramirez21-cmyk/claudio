#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Scraper de información PÚBLICA de un perfil de TikTok usando Playwright.

Qué hace
--------
Abre un Chromium real (no headless por defecto), carga la página del perfil
como lo haría cualquier persona sin iniciar sesión, espera a que el contenido
se renderice, hace scroll para cargar más videos y extrae únicamente lo que
es visible públicamente. El resultado se guarda en un JSON estructurado.

Qué NO hace (por diseño)
------------------------
- No inicia sesión ni usa cookies de sesión.
- No accede a datos privados.
- No intenta resolver ni evadir captchas, muros de login o bloqueos: si
  detecta cualquiera de esos casos, se detiene y lo reporta claramente.
- No usa trucos de "stealth" / anti-detección. Se comporta como un navegador
  normal y respeta la respuesta que el sitio decida dar.

Uso
---
    python tiktok_profile_scraper.py
    python tiktok_profile_scraper.py --url https://www.tiktok.com/@grupoinevita
    python tiktok_profile_scraper.py --scrolls 8 --delay 3 --out perfil.json
    python tiktok_profile_scraper.py --video-details 5   # abre N videos para
                                                         # leer likes/comentarios/compartidos

Códigos de salida
-----------------
    0 -> Éxito
    2 -> Acceso bloqueado (login requerido, captcha, rate limit, perfil no encontrado)
    3 -> Error técnico (timeout, navegador no disponible, etc.)
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sys.exit(
        "Falta Playwright. Instálalo con:\n"
        "    pip install playwright\n"
        "    playwright install chromium\n"
    )


# --------------------------------------------------------------------------- #
# Configuración por defecto
# --------------------------------------------------------------------------- #

DEFAULT_URL = "https://www.tiktok.com/@grupoinevita"
DEFAULT_OUTPUT = "tiktok_profile.json"

# User-Agent de un Chrome de escritorio normal. No es evasión: es simplemente
# presentarse como el navegador de escritorio que realmente estamos usando.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)


class AccessBlocked(Exception):
    """El sitio pide login, muestra captcha o bloquea el acceso: nos detenemos."""


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #

def pause(seconds: float, jitter: float = 0.4) -> None:
    """
    Espera con una pequeña variación aleatoria.

    El objetivo es no golpear el sitio con acciones inmediatas y consecutivas:
    un ritmo parecido al de una persona leyendo la página.
    """
    time.sleep(max(0.0, seconds + random.uniform(-jitter, jitter)))


def parse_count(raw: str | None) -> int | None:
    """
    Convierte el texto de un contador tal como se muestra ("1.2M", "12,4K",
    "3 456") a un entero aproximado. Devuelve None si no se puede interpretar.

    Nota: siempre guardamos también el texto original, porque el valor mostrado
    por TikTok ya viene redondeado y el original es el dato realmente "visible".
    """
    if not raw:
        return None

    text = raw.strip().replace(" ", " ")
    # Normaliza separadores: quita espacios de miles y usa punto decimal.
    text = text.replace(" ", "").replace(",", ".")

    match = re.match(r"^([\d.]+)\s*([KkMmBb])?$", text)
    if not match:
        # Caso "1.234.567": varios puntos = separadores de miles.
        digits = re.sub(r"[^\d]", "", text)
        return int(digits) if digits else None

    number_part, suffix = match.groups()

    # Si hay más de un punto son separadores de miles, no decimales.
    if number_part.count(".") > 1:
        try:
            return int(number_part.replace(".", ""))
        except ValueError:
            return None

    try:
        value = float(number_part)
    except ValueError:
        return None

    multiplier = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}
    if suffix:
        value *= multiplier[suffix.lower()]
    return int(value)


def counter(raw: str | None) -> dict[str, Any] | None:
    """Empaqueta un contador como {'raw': texto en pantalla, 'value': entero}."""
    if raw is None:
        return None
    return {"raw": raw.strip(), "value": parse_count(raw)}


def text_of(page, selector: str) -> str | None:
    """Devuelve el texto de un selector, o None si no existe / está vacío."""
    try:
        node = page.query_selector(selector)
        if node is None:
            return None
        value = (node.inner_text() or "").strip()
        return value or None
    except PlaywrightError:
        return None


def first_text(page, selectors: list[str]) -> str | None:
    """Prueba varios selectores en orden y devuelve el primer texto encontrado."""
    for selector in selectors:
        value = text_of(page, selector)
        if value:
            return value
    return None


# --------------------------------------------------------------------------- #
# Paso 1: detección de bloqueos (login / captcha / rate limit / no encontrado)
# --------------------------------------------------------------------------- #

def check_blocked(page, http_status: int | None) -> None:
    """
    Revisa si la página nos está negando el acceso público.

    Si detecta un muro de login, un captcha, un rate limit o un perfil
    inexistente, lanza AccessBlocked. Nunca intenta sortear la restricción:
    solo la identifica para poder reportarla con claridad.
    """
    # 1) Código HTTP explícito.
    if http_status is not None and http_status >= 400:
        if http_status == 404:
            raise AccessBlocked("HTTP 404: el perfil no existe o fue eliminado.")
        if http_status == 429:
            raise AccessBlocked(
                "HTTP 429: TikTok está limitando las peticiones (rate limit). "
                "Espera un rato antes de reintentar."
            )
        raise AccessBlocked(f"HTTP {http_status}: el servidor rechazó la carga de la página.")

    # 2) Captcha visible. TikTok usa varios contenedores según la variante.
    captcha_selectors = [
        "#captcha-verify-container",
        "#captcha_container",
        ".captcha_verify_container",
        "div[class*='captcha-verify']",
        "div[id*='captcha-verify']",
    ]
    for selector in captcha_selectors:
        node = page.query_selector(selector)
        if node and node.is_visible():
            raise AccessBlocked(
                "Se detectó un CAPTCHA de verificación. El script se detiene: "
                "no intenta resolverlo ni evadirlo."
            )

    # 3) Muro de login obligatorio (no el modal opcional que se puede cerrar).
    login_wall_selectors = [
        "div[id*='login-modal'] input[name='username']",
        "div[data-e2e='login-modal']",
    ]
    for selector in login_wall_selectors:
        node = page.query_selector(selector)
        if node and node.is_visible():
            # Si el perfil ya cargó detrás del modal, no es un muro real.
            if page.query_selector("[data-e2e='user-title']") is None:
                raise AccessBlocked(
                    "La página exige iniciar sesión para mostrar el contenido. "
                    "El script se detiene: no usa credenciales."
                )

    # 4) Mensajes de error o bloqueo en el cuerpo de la página.
    try:
        body_text = (page.inner_text("body") or "")[:4000].lower()
    except PlaywrightError:
        body_text = ""

    blocking_phrases = {
        "couldn't find this account": "El perfil no existe o no está disponible públicamente.",
        "no se ha podido encontrar esta cuenta": "El perfil no existe o no está disponible públicamente.",
        "this account is private": "La cuenta es privada; no hay contenido público que extraer.",
        "esta cuenta es privada": "La cuenta es privada; no hay contenido público que extraer.",
        "access denied": "TikTok denegó el acceso a esta página.",
        "acceso denegado": "TikTok denegó el acceso a esta página.",
        "too many requests": "Demasiadas peticiones (rate limit). Espera antes de reintentar.",
        "verify to continue": "TikTok solicita una verificación humana (captcha) para continuar.",
        "security check": "TikTok solicita una verificación de seguridad para continuar.",
    }
    for phrase, message in blocking_phrases.items():
        if phrase in body_text:
            raise AccessBlocked(message)


def dismiss_optional_modal(page) -> bool:
    """
    Cierra el modal *opcional* de "inicia sesión" que TikTok muestra a veces
    sobre un perfil que ya es visible.

    Esto no es evadir una restricción: el contenido ya está cargado y público
    detrás del modal, y cerrarlo es exactamente lo que hace cualquier visitante.
    Si el modal fuera obligatorio, check_blocked() ya habría detenido el script.
    """
    close_selectors = [
        "[data-e2e='modal-close-inner-button']",
        "div[id*='login-modal'] button[aria-label*='lose']",
        "button[aria-label='Close']",
    ]
    for selector in close_selectors:
        try:
            node = page.query_selector(selector)
            if node and node.is_visible():
                node.click(timeout=3000)
                pause(1.0)
                return True
        except PlaywrightError:
            continue
    return False


# --------------------------------------------------------------------------- #
# Paso 2: extracción de los datos del perfil
# --------------------------------------------------------------------------- #

def read_embedded_json(page) -> dict[str, Any]:
    """
    Lee el JSON que TikTok incrusta en la propia página para hidratar el
    frontend (#__UNIVERSAL_DATA_FOR_REHYDRATION__).

    Es contenido público de la misma página que ya renderizó el navegador; lo
    usamos solo como respaldo cuando un selector del DOM cambia o falla.
    Si no está disponible, devolvemos un dict vacío y seguimos con el DOM.
    """
    script = """
    () => {
        const el = document.querySelector('#__UNIVERSAL_DATA_FOR_REHYDRATION__')
                || document.querySelector('#SIGI_STATE');
        if (!el) return null;
        try { return JSON.parse(el.textContent); } catch (e) { return null; }
    }
    """
    try:
        data = page.evaluate(script)
    except PlaywrightError:
        return {}

    if not isinstance(data, dict):
        return {}

    scope = data.get("__DEFAULT_SCOPE__", {})
    detail = scope.get("webapp.user-detail", {})
    if isinstance(detail, dict) and detail:
        return detail

    # Formato antiguo (SIGI_STATE).
    user_module = data.get("UserModule", {})
    if isinstance(user_module, dict) and user_module:
        users = list((user_module.get("users") or {}).values())
        stats = list((user_module.get("stats") or {}).values())
        return {
            "userInfo": {
                "user": users[0] if users else {},
                "stats": stats[0] if stats else {},
            }
        }
    return {}


def extract_profile(page, embedded: dict[str, Any]) -> dict[str, Any]:
    """Extrae nombre de usuario, nombre visible, biografía y contadores."""
    user_info = embedded.get("userInfo", {}) if isinstance(embedded, dict) else {}
    user = user_info.get("user", {}) or {}
    stats = user_info.get("stats", {}) or {}

    # --- Nombre de usuario (@handle) y nombre para mostrar -------------------
    # En TikTok, data-e2e="user-title" es el @handle y "user-subtitle" el nombre
    # visible. En algunas variantes del layout aparecen invertidos, así que
    # también leemos el JSON incrustado como referencia.
    dom_title = text_of(page, "[data-e2e='user-title']")
    dom_subtitle = text_of(page, "[data-e2e='user-subtitle']")

    username = user.get("uniqueId") or dom_title
    display_name = user.get("nickname") or dom_subtitle or dom_title

    # --- Biografía -----------------------------------------------------------
    bio = user.get("signature")
    if not bio:
        bio = first_text(page, ["[data-e2e='user-bio']", "h2[data-e2e='user-bio']"])

    # --- Enlace del perfil (bio link), si lo hay -----------------------------
    bio_link = None
    try:
        node = page.query_selector("[data-e2e='user-link'] a, a[data-e2e='user-link']")
        if node:
            bio_link = (node.get_attribute("href") or node.inner_text() or "").strip() or None
    except PlaywrightError:
        pass

    # --- Contadores tal como se muestran en pantalla -------------------------
    followers_raw = text_of(page, "[data-e2e='followers-count']")
    following_raw = text_of(page, "[data-e2e='following-count']")
    likes_raw = text_of(page, "[data-e2e='likes-count']")

    followers = counter(followers_raw)
    following = counter(following_raw)
    likes = counter(likes_raw)

    # Respaldo desde el JSON incrustado si un contador no se pudo leer del DOM.
    if followers is None and stats.get("followerCount") is not None:
        followers = {"raw": None, "value": int(stats["followerCount"])}
    if following is None and stats.get("followingCount") is not None:
        following = {"raw": None, "value": int(stats["followingCount"])}
    if likes is None and stats.get("heartCount") is not None:
        likes = {"raw": None, "value": int(stats["heartCount"])}

    return {
        "username": f"@{username}" if username and not username.startswith("@") else username,
        "display_name": display_name,
        "bio": bio,
        "bio_link": bio_link,
        "verified": bool(user.get("verified")) if "verified" in user else None,
        "stats": {
            "followers": followers,
            "following": following,
            "likes": likes,
            "videos": (
                {"raw": None, "value": int(stats["videoCount"])}
                if stats.get("videoCount") is not None
                else None
            ),
        },
    }


# --------------------------------------------------------------------------- #
# Paso 3: scroll y extracción de la cuadrícula de videos
# --------------------------------------------------------------------------- #

VIDEO_ITEM_SELECTOR = "div[data-e2e='user-post-item']"


def count_videos(page) -> int:
    """Cuántos elementos de video hay renderizados en este momento."""
    try:
        return len(page.query_selector_all(VIDEO_ITEM_SELECTOR))
    except PlaywrightError:
        return 0


def scroll_to_load_videos(page, max_scrolls: int, delay: float) -> int:
    """
    Baja por la página para que TikTok cargue más videos (scroll infinito).

    Se detiene cuando el número de videos deja de crecer en dos intentos
    seguidos, o al alcanzar max_scrolls. Entre cada scroll espera `delay`
    segundos para no saturar el sitio.
    """
    previous = count_videos(page)
    stable_rounds = 0

    for index in range(max_scrolls):
        page.mouse.wheel(0, 4000)
        pause(delay)

        current = count_videos(page)
        print(f"   scroll {index + 1}/{max_scrolls} -> {current} videos visibles")

        if current == previous:
            stable_rounds += 1
            if stable_rounds >= 2:
                print("   no aparecen más videos; fin del scroll.")
                break
        else:
            stable_rounds = 0
        previous = current

        # Revisa en cada vuelta que no haya aparecido un captcha durante el scroll.
        check_blocked(page, None)

    return count_videos(page)


def extract_videos(page) -> list[dict[str, Any]]:
    """
    Extrae los videos visibles en la cuadrícula del perfil.

    En la cuadrícula TikTok solo muestra la descripción y el número de
    reproducciones. Los likes/comentarios/compartidos NO son visibles aquí;
    para eso hay que abrir cada video (ver --video-details).
    """
    script = """
    () => {
        const items = document.querySelectorAll("div[data-e2e='user-post-item']");
        return Array.from(items).map((item, index) => {
            const link = item.querySelector("a[href*='/video/']") || item.querySelector('a');
            const img = item.querySelector('img');
            const viewsEl = item.querySelector("[data-e2e='video-views']");
            const url = link ? link.href : null;
            let videoId = null;
            if (url) {
                const m = url.match(/\\/video\\/(\\d+)/);
                if (m) videoId = m[1];
            }
            return {
                position: index + 1,
                video_id: videoId,
                url: url,
                // El alt de la miniatura contiene la descripción del video.
                description: img ? (img.getAttribute('alt') || '').trim() : null,
                thumbnail: img ? (img.getAttribute('src') || null) : null,
                views_raw: viewsEl ? viewsEl.textContent.trim() : null,
                pinned: !!item.querySelector("[data-e2e='video-card-badge']"),
            };
        });
    }
    """
    try:
        raw_items = page.evaluate(script) or []
    except PlaywrightError as exc:
        print(f"   aviso: no se pudo leer la cuadrícula de videos ({exc})")
        return []

    videos: list[dict[str, Any]] = []
    for item in raw_items:
        videos.append(
            {
                "position": item["position"],
                "video_id": item["video_id"],
                "url": item["url"],
                "description": item["description"] or None,
                "thumbnail": item["thumbnail"],
                "pinned": item["pinned"],
                "views": counter(item["views_raw"]),
                # Se rellenan solo si se usa --video-details.
                "likes": None,
                "comments": None,
                "shares": None,
                "saves": None,
            }
        )
    return videos


# --------------------------------------------------------------------------- #
# Paso 4 (opcional): abrir videos individuales para leer sus contadores
# --------------------------------------------------------------------------- #

def enrich_video_details(page, videos: list[dict[str, Any]], limit: int, delay: float) -> None:
    """
    Abre los primeros `limit` videos y lee likes / comentarios / compartidos,
    que solo son visibles en la página del video, no en la cuadrícula.

    Modifica la lista `videos` in-place. Cada visita respeta el delay, y ante
    cualquier bloqueo se detiene el enriquecimiento (pero conserva lo ya obtenido).
    """
    targets = [v for v in videos if v["url"]][:limit]
    if not targets:
        return

    print(f"\n[5/6] Abriendo {len(targets)} video(s) para leer sus contadores...")

    for video in targets:
        try:
            print(f"   -> video {video['position']}: {video['url']}")
            response = page.goto(video["url"], wait_until="domcontentloaded", timeout=45_000)
            pause(delay)

            # Si al abrir el video aparece un captcha o un muro, paramos aquí.
            check_blocked(page, response.status if response else None)

            # Espera breve a que aparezcan los contadores del reproductor.
            try:
                page.wait_for_selector("[data-e2e='like-count']", timeout=12_000)
            except PlaywrightTimeout:
                print("      contadores no visibles en esta página; se omite.")
                continue

            video["likes"] = counter(text_of(page, "[data-e2e='like-count']"))
            video["comments"] = counter(text_of(page, "[data-e2e='comment-count']"))
            video["shares"] = counter(
                first_text(page, ["[data-e2e='share-count']", "[data-e2e='undefined-count']"])
            )
            video["saves"] = counter(text_of(page, "[data-e2e='favorite-count']"))

            # Descripción completa del video (más fiable que el alt de la miniatura).
            full_desc = first_text(page, ["[data-e2e='browse-video-desc']", "[data-e2e='video-desc']"])
            if full_desc:
                video["description"] = full_desc

        except AccessBlocked as exc:
            print(f"      bloqueo detectado: {exc}")
            print("      se detiene la lectura de videos individuales.")
            break
        except (PlaywrightError, PlaywrightTimeout) as exc:
            print(f"      no se pudo leer este video ({type(exc).__name__}); se continúa.")
            continue

        pause(delay)


# --------------------------------------------------------------------------- #
# Orquestación
# --------------------------------------------------------------------------- #

def scrape(url: str, args: argparse.Namespace) -> dict[str, Any]:
    """Ejecuta el flujo completo y devuelve el diccionario de resultados."""
    result: dict[str, Any] = {
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "profile_url": url,
        "status": "ok",
        "profile": {},
        "videos": [],
        "notes": [],
    }

    with sync_playwright() as playwright:
        # --- Lanzar el navegador --------------------------------------------
        print(f"[1/6] Lanzando Chromium (headless={args.headless})...")
        launch_options: dict[str, Any] = {"headless": args.headless}
        if args.browser_path:
            launch_options["executable_path"] = args.browser_path

        try:
            browser = playwright.chromium.launch(**launch_options)
        except PlaywrightError as exc:
            raise RuntimeError(
                f"No se pudo lanzar Chromium: {exc}\n"
                "Si estás en un servidor sin pantalla, usa --headless "
                "o ejecuta con 'xvfb-run -a python tiktok_profile_scraper.py'."
            ) from exc

        # Contexto de navegador normal: idioma, zona horaria y tamaño de ventana
        # de un escritorio corriente. Sin parches anti-detección.
        context = browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 900},
            locale="es-ES",
            timezone_id="Europe/Madrid",
        )
        page = context.new_page()

        try:
            # --- Cargar el perfil -------------------------------------------
            print(f"[2/6] Abriendo {url} ...")
            response = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            status = response.status if response else None
            print(f"      HTTP {status}")

            # Espera inicial para que el JavaScript pinte el contenido.
            pause(args.delay + 1.5)

            # --- Comprobar bloqueos ANTES de tocar nada ---------------------
            print("[3/6] Comprobando login / captcha / bloqueos...")
            check_blocked(page, status)

            # Si hay un modal opcional encima de un perfil ya cargado, lo cerramos.
            if dismiss_optional_modal(page):
                print("      se cerró un modal opcional de inicio de sesión.")
                result["notes"].append(
                    "Se cerró un modal opcional de login; el contenido ya era público."
                )

            # Espera a que el encabezado del perfil exista realmente.
            try:
                page.wait_for_selector("[data-e2e='user-title']", timeout=20_000)
            except PlaywrightTimeout:
                # Puede ser un cambio de maquetación o un bloqueo tardío: revisamos.
                check_blocked(page, None)
                result["notes"].append(
                    "No apareció el selector del encabezado; se usaron datos "
                    "del JSON incrustado en la página como respaldo."
                )

            # --- Datos del perfil -------------------------------------------
            print("[4/6] Extrayendo datos del perfil...")
            embedded = read_embedded_json(page)
            result["profile"] = extract_profile(page, embedded)

            username = result["profile"].get("username")
            if not username:
                raise AccessBlocked(
                    "No se pudo leer ningún dato del perfil. La página no "
                    "entregó contenido público (posible bloqueo silencioso)."
                )
            print(f"      perfil: {username} — {result['profile'].get('display_name')}")

            # --- Videos ------------------------------------------------------
            print(f"[5/6] Cargando videos (hasta {args.scrolls} scrolls)...")
            initial = count_videos(page)
            print(f"   {initial} videos visibles antes de hacer scroll")
            if args.scrolls > 0:
                scroll_to_load_videos(page, args.scrolls, args.delay)

            result["videos"] = extract_videos(page)
            print(f"      {len(result['videos'])} videos extraídos de la cuadrícula")

            if result["videos"]:
                result["notes"].append(
                    "En la cuadrícula del perfil TikTok solo muestra descripción y "
                    "reproducciones. Los likes/comentarios/compartidos requieren abrir "
                    "cada video: usa --video-details N para obtenerlos."
                )

            # --- Contadores por video (opcional) -----------------------------
            if args.video_details > 0:
                enrich_video_details(page, result["videos"], args.video_details, args.delay)

        finally:
            # Cierre ordenado del navegador pase lo que pase.
            print("[6/6] Cerrando el navegador...")
            try:
                context.close()
                browser.close()
            except PlaywrightError:
                pass

    return result


def save_json(data: dict[str, Any], path: Path) -> None:
    """Guarda el resultado como JSON con codificación UTF-8 legible."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nResultados guardados en: {path.resolve()}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extrae información pública de un perfil de TikTok con Playwright.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--url", default=DEFAULT_URL, help="URL del perfil de TikTok.")
    parser.add_argument("--out", default=DEFAULT_OUTPUT, help="Archivo JSON de salida.")
    parser.add_argument(
        "--scrolls", type=int, default=6,
        help="Número máximo de scrolls para cargar más videos (0 = sin scroll).",
    )
    parser.add_argument(
        "--delay", type=float, default=2.5,
        help="Segundos de espera entre acciones (con variación aleatoria).",
    )
    parser.add_argument(
        "--video-details", type=int, default=0, metavar="N",
        help="Abre los primeros N videos para leer likes/comentarios/compartidos.",
    )
    parser.add_argument(
        "--headless", action="store_true",
        help="Ejecuta sin ventana. Por defecto el navegador es visible (headless=False).",
    )
    parser.add_argument(
        "--browser-path", default=None, metavar="RUTA",
        help="Ruta a un ejecutable de Chromium concreto. Solo es necesario si "
             "no quieres usar el Chromium que instala 'playwright install'.",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()

    print("=" * 68)
    print("Scraper de perfil público de TikTok (Playwright)")
    print(f"Perfil : {args.url}")
    print(f"Salida : {args.out}")
    print("=" * 68)

    try:
        data = scrape(args.url, args)

    except AccessBlocked as exc:
        # Caso previsto: el sitio no permite el acceso público. Reportar y salir.
        print("\n" + "!" * 68)
        print("ACCESO BLOQUEADO — el script se detiene sin intentar evadirlo.")
        print(f"Motivo: {exc}")
        print("!" * 68)
        save_json(
            {
                "scraped_at": datetime.now(timezone.utc).isoformat(),
                "profile_url": args.url,
                "status": "blocked",
                "reason": str(exc),
                "profile": {},
                "videos": [],
            },
            Path(args.out),
        )
        return 2

    except (PlaywrightTimeout, RuntimeError) as exc:
        print(f"\nERROR técnico: {exc}", file=sys.stderr)
        return 3

    except PlaywrightError as exc:
        print(f"\nERROR de Playwright: {exc}", file=sys.stderr)
        return 3

    except KeyboardInterrupt:
        print("\nInterrumpido por el usuario.", file=sys.stderr)
        return 3

    save_json(data, Path(args.out))

    # Resumen legible en consola.
    profile = data["profile"]
    stats = profile.get("stats", {})
    print("\n--- Resumen -------------------------------------------------------")
    print(f"Usuario     : {profile.get('username')}")
    print(f"Nombre      : {profile.get('display_name')}")
    bio = (profile.get("bio") or "").replace("\n", " / ")
    print(f"Biografía   : {bio[:120] or '(vacía)'}")
    for key, label in (("followers", "Seguidores"), ("following", "Siguiendo"), ("likes", "Likes")):
        item = stats.get(key)
        if item:
            print(f"{label:<12}: {item.get('raw') or item.get('value')}")
    print(f"Videos      : {len(data['videos'])}")
    print("-------------------------------------------------------------------")
    return 0


if __name__ == "__main__":
    sys.exit(main())

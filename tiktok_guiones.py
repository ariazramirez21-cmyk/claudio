#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Extrae los GUIONES (texto hablado) de los últimos N videos de un perfil de TikTok.

Qué es aquí un "guión"
----------------------
La transcripción de lo que se dice en el video. TikTok genera subtítulos
automáticos (ASR) para gran parte de los videos y los expone como una pista
WebVTT enlazada desde la propia página pública del video. Ese es el guión que
recuperamos. Si un video no tiene subtítulos disponibles, se reporta como tal
(no se inventa nada) y queda al menos su descripción/caption.

Flujo
-----
1. Abre el perfil en un Chromium real (visible por defecto).
2. Comprueba que no haya login obligatorio, captcha ni bloqueo.
3. Hace scroll hasta reunir los N videos más recientes (los fijados/pinned se
   apartan, porque aparecen arriba pero NO son los más nuevos).
4. Abre cada video, localiza su pista de subtítulos y la descarga.
5. Convierte el WebVTT a texto corrido y lo guarda en un JSON (y opcionalmente
   en un .txt por video).

Uso
---
    python tiktok_guiones.py
    python tiktok_guiones.py --url https://www.tiktok.com/@otro --limit 10
    python tiktok_guiones.py --txt-dir guiones/ --delay 3
    python tiktok_guiones.py --headless          # servidores sin pantalla

Códigos de salida
-----------------
    0 -> Éxito
    2 -> Acceso bloqueado (login, captcha, rate limit, perfil no encontrado)
    3 -> Error técnico
"""

from __future__ import annotations

import argparse
import html as html_lib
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


DEFAULT_URL = "https://www.tiktok.com/@grupoinevita"
DEFAULT_OUTPUT = "guiones.json"
DEFAULT_LIMIT = 10

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

VIDEO_ITEM_SELECTOR = "div[data-e2e='user-post-item']"


class AccessBlocked(Exception):
    """El sitio pide login, muestra captcha o bloquea: nos detenemos."""


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #

def pause(seconds: float, jitter: float = 0.4) -> None:
    """Espera con variación aleatoria, para no encadenar acciones inmediatas."""
    time.sleep(max(0.0, seconds + random.uniform(-jitter, jitter)))


def parse_vtt(raw: str) -> str:
    """
    Convierte una pista WebVTT en texto corrido.

    Descarta la cabecera, los números de cue, las marcas de tiempo y las
    etiquetas de estilo (<c>, <00:00:01.000>, ...). Además elimina líneas
    repetidas consecutivas, porque los subtítulos automáticos suelen repetir
    la frase anterior mientras se va completando.
    """
    if not raw:
        return ""

    lines: list[str] = []
    for line in raw.splitlines():
        line = line.strip()

        # Vacías, cabecera y bloques de metadatos.
        if not line or line.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        # Marcas de tiempo: "00:00:01.000 --> 00:00:03.500"
        if "-->" in line:
            continue
        # Número de cue suelto.
        if line.isdigit():
            continue

        # Etiquetas internas de karaoke/estilo.
        line = re.sub(r"<[^>]+>", "", line)
        line = line.replace("&nbsp;", " ").strip()
        if not line:
            continue

        # Evita repetir la línea anterior (típico del ASR incremental).
        if lines and lines[-1] == line:
            continue
        lines.append(line)

    return " ".join(lines).strip()


def check_blocked(page, http_status: int | None) -> None:
    """
    Detecta si la página nos niega el acceso público.

    Nunca intenta sortear la restricción: solo la identifica para reportarla.
    """
    if http_status is not None and http_status >= 400:
        if http_status == 404:
            raise AccessBlocked("HTTP 404: el perfil o video no existe.")
        if http_status == 429:
            raise AccessBlocked(
                "HTTP 429: TikTok está limitando las peticiones (rate limit). "
                "Espera antes de reintentar y sube --delay."
            )
        raise AccessBlocked(f"HTTP {http_status}: el servidor rechazó la página.")

    # Captcha visible (TikTok usa varios contenedores según la variante).
    for selector in (
        "#captcha-verify-container",
        "#captcha_container",
        ".captcha_verify_container",
        "div[class*='captcha-verify']",
        "div[id*='captcha-verify']",
    ):
        node = page.query_selector(selector)
        if node and node.is_visible():
            raise AccessBlocked(
                "Se detectó un CAPTCHA. El script se detiene: no lo resuelve ni lo evade."
            )

    # Muro de login obligatorio (no el modal opcional sobre contenido ya cargado).
    for selector in ("div[id*='login-modal'] input[name='username']", "div[data-e2e='login-modal']"):
        node = page.query_selector(selector)
        if node and node.is_visible():
            if page.query_selector("[data-e2e='user-title']") is None:
                raise AccessBlocked(
                    "La página exige iniciar sesión. El script se detiene: no usa credenciales."
                )

    # Mensajes de bloqueo en el cuerpo.
    try:
        body = (page.inner_text("body") or "")[:4000].lower()
    except PlaywrightError:
        body = ""

    for phrase, message in {
        "couldn't find this account": "El perfil no existe o no está disponible públicamente.",
        "no se ha podido encontrar esta cuenta": "El perfil no existe o no está disponible públicamente.",
        "this account is private": "La cuenta es privada; no hay contenido público que extraer.",
        "esta cuenta es privada": "La cuenta es privada; no hay contenido público que extraer.",
        "access denied": "TikTok denegó el acceso a esta página.",
        "too many requests": "Demasiadas peticiones (rate limit). Espera antes de reintentar.",
        "verify to continue": "TikTok solicita verificación humana (captcha).",
        "security check": "TikTok solicita una verificación de seguridad.",
    }.items():
        if phrase in body:
            raise AccessBlocked(message)


def dismiss_optional_modal(page) -> bool:
    """
    Cierra el modal *opcional* de login que TikTok superpone a veces sobre
    contenido ya cargado y público. Si el muro fuera obligatorio, check_blocked()
    ya habría detenido el script antes de llegar aquí.
    """
    for selector in (
        "[data-e2e='modal-close-inner-button']",
        "div[id*='login-modal'] button[aria-label*='lose']",
        "button[aria-label='Close']",
    ):
        try:
            node = page.query_selector(selector)
            if node and node.is_visible():
                node.click(timeout=3000)
                pause(1.0)
                return True
        except PlaywrightError:
            continue
    return False


def read_embedded_json(page) -> dict[str, Any]:
    """
    Lee el JSON que TikTok incrusta en la página para hidratar su frontend
    (#__UNIVERSAL_DATA_FOR_REHYDRATION__). Es contenido público de la misma
    página que el navegador ya renderizó.
    """
    script = """
    () => {
        const el = document.querySelector('#__UNIVERSAL_DATA_FOR_REHYDRATION__');
        if (!el) return null;
        try { return JSON.parse(el.textContent); } catch (e) { return null; }
    }
    """
    try:
        data = page.evaluate(script)
    except PlaywrightError:
        return {}
    return data.get("__DEFAULT_SCOPE__", {}) if isinstance(data, dict) else {}


# --------------------------------------------------------------------------- #
# Paso 1: reunir los últimos N videos del perfil
# --------------------------------------------------------------------------- #

def collect_recent_videos(page, limit: int, delay: float, max_scrolls: int) -> list[dict[str, Any]]:
    """
    Devuelve los `limit` videos MÁS RECIENTES de la cuadrícula del perfil.

    Detalle importante: TikTok muestra los videos fijados (pinned) al principio
    de la cuadrícula aunque sean antiguos. Por eso los apartamos y tomamos los
    más nuevos de entre los no fijados, cuyo orden en la cuadrícula sí es
    cronológico inverso.
    """
    script = """
    () => {
        const items = document.querySelectorAll("div[data-e2e='user-post-item']");
        return Array.from(items).map((item, index) => {
            const link = item.querySelector("a[href*='/video/']") || item.querySelector('a');
            const img = item.querySelector('img');
            const url = link ? link.href : null;
            const m = url ? url.match(/\\/video\\/(\\d+)/) : null;
            return {
                grid_position: index + 1,
                video_id: m ? m[1] : null,
                url: url,
                caption_preview: img ? (img.getAttribute('alt') || '').trim() : null,
                pinned: !!item.querySelector("[data-e2e='video-card-badge']"),
            };
        }).filter(v => v.url && v.video_id);
    }
    """

    def read_grid() -> list[dict[str, Any]]:
        try:
            return page.evaluate(script) or []
        except PlaywrightError:
            return []

    items = read_grid()
    not_pinned = [v for v in items if not v["pinned"]]
    scrolls = 0

    # Sigue bajando hasta tener suficientes videos no fijados (o agotar la página).
    while len(not_pinned) < limit and scrolls < max_scrolls:
        previous_total = len(items)
        page.mouse.wheel(0, 4000)
        pause(delay)
        scrolls += 1

        # Un captcha puede aparecer a mitad del scroll.
        check_blocked(page, None)

        items = read_grid()
        not_pinned = [v for v in items if not v["pinned"]]
        print(f"   scroll {scrolls}: {len(items)} videos ({len(not_pinned)} sin fijar)")

        if len(items) == previous_total:
            print("   no aparecen más videos; fin del scroll.")
            break

    pinned_count = len(items) - len(not_pinned)
    if pinned_count:
        print(f"   {pinned_count} video(s) fijado(s) apartado(s) del cálculo de 'más recientes'.")

    return not_pinned[:limit]


# --------------------------------------------------------------------------- #
# Paso 2: extraer el guión de un video
# --------------------------------------------------------------------------- #

def pick_subtitle_track(subtitle_infos: list[dict[str, Any]]) -> dict[str, Any] | None:
    """
    Elige la mejor pista de subtítulos disponible.

    Prioriza, en este orden:
      1. Subtítulos en el idioma original (Source distinto de 'MT', que indica
         traducción automática) — es el guión real, no una traducción.
      2. Cualquier otra pista disponible.
    """
    if not subtitle_infos:
        return None

    usable = [s for s in subtitle_infos if s.get("Url")]
    if not usable:
        return None

    original = [s for s in usable if (s.get("Source") or "").upper() != "MT"]
    return (original or usable)[0]


def extract_guion(page, video: dict[str, Any], delay: float) -> dict[str, Any]:
    """
    Abre la página de un video y recupera su guión (transcripción).

    Devuelve el registro completo del video, incluyendo el caption y la fecha
    de publicación. Si no hay subtítulos, `guion` queda en None y `guion_origen`
    lo explica — nunca se rellena con texto inventado.
    """
    record: dict[str, Any] = {
        "video_id": video["video_id"],
        "url": video["url"],
        "published_at": None,
        "caption": video.get("caption_preview") or None,
        "guion": None,
        "guion_origen": "no_disponible",
        "idioma": None,
        "palabras": 0,
    }

    response = page.goto(video["url"], wait_until="domcontentloaded", timeout=45_000)
    pause(delay)

    # Un video puede estar borrado o exigir verificación aunque el perfil no.
    check_blocked(page, response.status if response else None)

    scope = read_embedded_json(page)
    item = (scope.get("webapp.video-detail", {}) or {}).get("itemInfo", {}).get("itemStruct", {})

    if not item:
        record["guion_origen"] = "sin_datos_en_pagina"
        return record

    # Caption completo y fecha real de publicación (createTime es epoch en segundos).
    if item.get("desc"):
        record["caption"] = item["desc"]
    if item.get("createTime"):
        try:
            record["published_at"] = datetime.fromtimestamp(
                int(item["createTime"]), tz=timezone.utc
            ).isoformat()
        except (ValueError, OSError, TypeError):
            pass

    # La pista de subtítulos vive dentro del objeto de video.
    subtitle_infos = (item.get("video", {}) or {}).get("subtitleInfos") or []
    track = pick_subtitle_track(subtitle_infos)

    if track is None:
        record["guion_origen"] = "video_sin_subtitulos"
        return record

    record["idioma"] = track.get("LanguageCodeName") or track.get("LanguageID")

    # Descarga la pista usando el contexto del propio navegador, para que la
    # petición lleve las mismas cabeceras que la página que ya está cargada.
    try:
        vtt_response = page.request.get(track["Url"], timeout=30_000)
        if not vtt_response.ok:
            record["guion_origen"] = f"error_descarga_subtitulos_http_{vtt_response.status}"
            return record
        text = parse_vtt(vtt_response.text())
    except PlaywrightError as exc:
        record["guion_origen"] = f"error_descarga_subtitulos ({type(exc).__name__})"
        return record

    if not text:
        record["guion_origen"] = "subtitulos_vacios"
        return record

    record["guion"] = text
    record["palabras"] = len(text.split())
    # 'ASR' = generado automáticamente por reconocimiento de voz.
    record["guion_origen"] = (
        "subtitulos_automaticos" if (track.get("Source") or "").upper() == "ASR"
        else "subtitulos_del_creador"
    )
    return record


# --------------------------------------------------------------------------- #
# Orquestación
# --------------------------------------------------------------------------- #

def scrape(args: argparse.Namespace) -> dict[str, Any]:
    """Ejecuta el flujo completo y devuelve el diccionario de resultados."""
    result: dict[str, Any] = {
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "profile_url": args.url,
        "status": "ok",
        "solicitados": args.limit,
        "videos": [],
        "notes": [],
    }

    with sync_playwright() as playwright:
        print(f"[1/5] Lanzando Chromium (headless={args.headless})...")
        launch_options: dict[str, Any] = {"headless": args.headless}
        if args.browser_path:
            launch_options["executable_path"] = args.browser_path

        try:
            browser = playwright.chromium.launch(**launch_options)
        except PlaywrightError as exc:
            raise RuntimeError(
                f"No se pudo lanzar Chromium: {exc}\n"
                "En un servidor sin pantalla usa --headless o "
                "'xvfb-run -a python tiktok_guiones.py'."
            ) from exc

        # Contexto de navegador de escritorio normal, sin parches anti-detección.
        context = browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 900},
            locale="es-ES",
            timezone_id="Europe/Madrid",
        )
        page = context.new_page()

        try:
            # --- Perfil ------------------------------------------------------
            print(f"[2/5] Abriendo el perfil {args.url} ...")
            response = page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            print(f"      HTTP {response.status if response else '?'}")
            pause(args.delay + 1.5)

            print("[3/5] Comprobando login / captcha / bloqueos...")
            check_blocked(page, response.status if response else None)
            if dismiss_optional_modal(page):
                result["notes"].append(
                    "Se cerró un modal opcional de login; el contenido ya era público."
                )

            try:
                page.wait_for_selector(VIDEO_ITEM_SELECTOR, timeout=20_000)
            except PlaywrightTimeout:
                check_blocked(page, None)
                raise AccessBlocked(
                    "No apareció ningún video en el perfil. Puede estar vacío, ser "
                    "privado, o TikTok no entregó el contenido público."
                )

            # --- Selección de los últimos N ----------------------------------
            print(f"[4/5] Reuniendo los {args.limit} videos más recientes...")
            videos = collect_recent_videos(page, args.limit, args.delay, args.max_scrolls)
            print(f"      {len(videos)} video(s) seleccionado(s)")

            if len(videos) < args.limit:
                result["notes"].append(
                    f"Se pidieron {args.limit} videos pero solo se encontraron {len(videos)} "
                    "sin fijar en el perfil."
                )

            # --- Guiones ------------------------------------------------------
            print(f"[5/5] Extrayendo guiones ({args.delay}s entre videos)...")
            for index, video in enumerate(videos, start=1):
                print(f"   [{index}/{len(videos)}] {video['url']}")
                try:
                    record = extract_guion(page, video, args.delay)
                except AccessBlocked:
                    # Un bloqueo a mitad de camino detiene todo, pero conservamos
                    # los guiones ya obtenidos.
                    raise
                except (PlaywrightError, PlaywrightTimeout) as exc:
                    print(f"       error al leer este video ({type(exc).__name__}); se continúa.")
                    record = {
                        "video_id": video["video_id"],
                        "url": video["url"],
                        "published_at": None,
                        "caption": video.get("caption_preview"),
                        "guion": None,
                        "guion_origen": f"error ({type(exc).__name__})",
                        "idioma": None,
                        "palabras": 0,
                    }

                if record["guion"]:
                    print(f"       guión obtenido: {record['palabras']} palabras ({record['idioma']})")
                else:
                    print(f"       sin guión: {record['guion_origen']}")

                result["videos"].append(record)
                pause(args.delay)

            # Ordena de más reciente a más antiguo cuando tengamos las fechas.
            result["videos"].sort(key=lambda v: v["published_at"] or "", reverse=True)

        finally:
            print("Cerrando el navegador...")
            try:
                context.close()
                browser.close()
            except PlaywrightError:
                pass

    return result


# --------------------------------------------------------------------------- #
# Salida HTML
# --------------------------------------------------------------------------- #

HTML_TEMPLATE = """<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITULO__</title>
<style>
  :root {
    --bg: #f6f7f9; --card: #ffffff; --text: #1a1c1f; --muted: #667085;
    --border: #e3e6ea; --accent: #3b5bdb; --accent-soft: #eef2ff;
    --warn-bg: #fff7e6; --warn-text: #8a5a00; --warn-border: #ffe0a3;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #14161a; --card: #1c1f24; --text: #e8eaed; --muted: #9aa3af;
      --border: #2b2f36; --accent: #8ea3ff; --accent-soft: #22273a;
      --warn-bg: #2e2415; --warn-text: #ffc978; --warn-border: #4a3a1c;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 16px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  }
  .wrap { max-width: 860px; margin: 0 auto; padding: 32px 20px 64px; }
  header h1 { font-size: 1.6rem; margin: 0 0 4px; }
  header .sub { color: var(--muted); font-size: .9rem; margin-bottom: 20px; }
  header .sub a { color: var(--accent); }

  .stats { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 20px; }
  .stat {
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 14px; min-width: 110px;
  }
  .stat b { display: block; font-size: 1.35rem; line-height: 1.2; }
  .stat span { color: var(--muted); font-size: .78rem; text-transform: uppercase; letter-spacing: .04em; }

  .toolbar { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 22px; }
  #buscar {
    flex: 1 1 240px; padding: 10px 14px; border-radius: 10px; font-size: .95rem;
    border: 1px solid var(--border); background: var(--card); color: var(--text);
  }
  button {
    padding: 10px 14px; border-radius: 10px; cursor: pointer; font-size: .9rem;
    border: 1px solid var(--border); background: var(--card); color: var(--text);
  }
  button:hover { border-color: var(--accent); color: var(--accent); }

  .aviso {
    background: var(--warn-bg); color: var(--warn-text); border: 1px solid var(--warn-border);
    border-radius: 10px; padding: 12px 16px; margin-bottom: 22px; font-size: .9rem;
  }
  .aviso ul { margin: 6px 0 0; padding-left: 20px; }

  article {
    background: var(--card); border: 1px solid var(--border); border-radius: 14px;
    padding: 20px 22px; margin-bottom: 16px;
  }
  article.sin-guion { opacity: .72; }
  .cab { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; margin-bottom: 6px; }
  .num {
    background: var(--accent-soft); color: var(--accent); font-weight: 700;
    border-radius: 7px; padding: 2px 9px; font-size: .82rem;
  }
  .fecha { color: var(--muted); font-size: .85rem; }
  .badge {
    margin-left: auto; font-size: .72rem; color: var(--muted);
    border: 1px solid var(--border); border-radius: 20px; padding: 2px 10px;
  }
  .caption { color: var(--muted); font-size: .9rem; margin: 0 0 14px; }
  .guion { white-space: pre-wrap; margin: 0 0 14px; }
  .vacio { color: var(--muted); font-style: italic; margin: 0 0 14px; }
  .pie { display: flex; gap: 14px; align-items: center; font-size: .82rem; flex-wrap: wrap; }
  .pie a { color: var(--accent); }
  .pie .palabras { color: var(--muted); margin-left: auto; }
  .oculto { display: none; }

  @media print {
    body { background: #fff; }
    .toolbar, .pie button { display: none; }
    article { break-inside: avoid; border-color: #ccc; }
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>__TITULO__</h1>
    <div class="sub">
      <a href="__PERFIL_URL__" target="_blank" rel="noopener">__PERFIL_URL__</a>
      &middot; extraído el __FECHA__
    </div>
  </header>

  <div class="stats">
    <div class="stat"><b>__N_VIDEOS__</b><span>videos</span></div>
    <div class="stat"><b>__N_CON__</b><span>con guión</span></div>
    <div class="stat"><b>__N_SIN__</b><span>sin guión</span></div>
    <div class="stat"><b>__N_PALABRAS__</b><span>palabras</span></div>
  </div>

  __AVISOS__

  <div class="toolbar">
    <input id="buscar" type="search" placeholder="Buscar en los guiones..." autocomplete="off">
    <button id="copiar-todo">Copiar todos los guiones</button>
    <button onclick="window.print()">Imprimir / PDF</button>
  </div>

  <main id="lista">
__TARJETAS__
  </main>
  <p id="sin-resultados" class="vacio oculto">Ningún guión coincide con la búsqueda.</p>
</div>

<script>
  // Filtro en vivo: oculta las tarjetas que no contienen el texto buscado.
  const buscador = document.getElementById('buscar');
  const tarjetas = Array.from(document.querySelectorAll('article'));
  const avisoVacio = document.getElementById('sin-resultados');

  buscador.addEventListener('input', () => {
    const q = buscador.value.trim().toLowerCase();
    let visibles = 0;
    tarjetas.forEach(t => {
      const coincide = !q || t.innerText.toLowerCase().includes(q);
      t.classList.toggle('oculto', !coincide);
      if (coincide) visibles++;
    });
    avisoVacio.classList.toggle('oculto', visibles > 0);
  });

  // Copia el texto de un guión concreto al portapapeles.
  async function copiar(boton, texto) {
    try {
      await navigator.clipboard.writeText(texto);
      const original = boton.textContent;
      boton.textContent = 'Copiado';
      setTimeout(() => { boton.textContent = original; }, 1500);
    } catch (e) {
      boton.textContent = 'No se pudo copiar';
    }
  }

  document.querySelectorAll('button[data-copiar]').forEach(boton => {
    boton.addEventListener('click', () => {
      const guion = boton.closest('article').querySelector('.guion');
      copiar(boton, guion ? guion.innerText : '');
    });
  });

  document.getElementById('copiar-todo').addEventListener('click', (ev) => {
    const todo = Array.from(document.querySelectorAll('article:not(.oculto)'))
      .map(t => {
        const g = t.querySelector('.guion');
        if (!g) return null;
        const cab = t.querySelector('.num').textContent + ' ' + t.querySelector('.fecha').textContent;
        return cab + String.fromCharCode(10) + g.innerText;
      })
      .filter(Boolean)
      .join(String.fromCharCode(10, 10) + '---' + String.fromCharCode(10, 10));
    copiar(ev.currentTarget, todo);
  });
</script>
</body>
</html>
"""

# Etiquetas legibles para el motivo por el que un video no tiene guión.
ORIGEN_LEGIBLE = {
    "subtitulos_automaticos": "subtítulos automáticos",
    "subtitulos_del_creador": "subtítulos del creador",
    "video_sin_subtitulos": "el video no tiene subtítulos",
    "subtitulos_vacios": "subtítulos vacíos",
    "sin_datos_en_pagina": "la página no expuso los datos",
    "no_disponible": "no disponible",
}


def _fecha_legible(iso: str | None) -> str:
    """Convierte una fecha ISO a 'DD/MM/AAAA'. Devuelve texto neutro si falta."""
    if not iso:
        return "fecha desconocida"
    try:
        return datetime.fromisoformat(iso).strftime("%d/%m/%Y")
    except ValueError:
        return iso


def render_html(data: dict[str, Any]) -> str:
    """
    Construye una página HTML autocontenida con los guiones extraídos.

    Sin dependencias externas: todo el CSS y el JS van embebidos, así que el
    archivo se puede abrir, enviar o archivar tal cual. Los videos sin guión
    se muestran igualmente, indicando el motivo, para que la lista refleje lo
    que realmente hay y no solo lo que salió bien.
    """
    videos = data.get("videos", [])
    con_guion = [v for v in videos if v.get("guion")]

    tarjetas: list[str] = []
    for index, video in enumerate(videos, start=1):
        origen = video.get("guion_origen") or "no_disponible"
        etiqueta = ORIGEN_LEGIBLE.get(origen, origen)
        caption = html_lib.escape(video.get("caption") or "")
        url = html_lib.escape(video.get("url") or "#")

        if video.get("guion"):
            cuerpo = f'<p class="guion">{html_lib.escape(video["guion"])}</p>'
            clase = ""
            pie_extra = (
                f'<button data-copiar>Copiar guión</button>'
                f'<span class="palabras">{video.get("palabras", 0)} palabras</span>'
            )
        else:
            cuerpo = f'<p class="vacio">Sin guión disponible &mdash; {html_lib.escape(etiqueta)}.</p>'
            clase = " sin-guion"
            pie_extra = ""

        tarjetas.append(
            f"""    <article class="tarjeta{clase}">
      <div class="cab">
        <span class="num">#{index}</span>
        <span class="fecha">{html_lib.escape(_fecha_legible(video.get("published_at")))}</span>
        <span class="badge">{html_lib.escape(etiqueta)}</span>
      </div>
      {f'<p class="caption">{caption}</p>' if caption else ''}
      {cuerpo}
      <div class="pie">
        <a href="{url}" target="_blank" rel="noopener">Ver en TikTok</a>
        {pie_extra}
      </div>
    </article>"""
        )

    # Las notas del scraper (videos fijados apartados, menos videos de los
    # pedidos, etc.) se muestran arriba para que el contexto no se pierda.
    notas = data.get("notes") or []
    if notas:
        items = "".join(f"<li>{html_lib.escape(n)}</li>" for n in notas)
        avisos = f'<div class="aviso"><strong>Notas de la extracción</strong><ul>{items}</ul></div>'
    else:
        avisos = ""

    perfil_url = data.get("profile_url") or ""
    titulo = f"Guiones de {perfil_url.rstrip('/').split('/')[-1] or 'TikTok'}"

    reemplazos = {
        "__TITULO__": html_lib.escape(titulo),
        "__PERFIL_URL__": html_lib.escape(perfil_url),
        "__FECHA__": html_lib.escape(_fecha_legible(data.get("scraped_at"))),
        "__N_VIDEOS__": str(len(videos)),
        "__N_CON__": str(len(con_guion)),
        "__N_SIN__": str(len(videos) - len(con_guion)),
        "__N_PALABRAS__": str(sum(v.get("palabras", 0) for v in con_guion)),
        "__AVISOS__": avisos,
        "__TARJETAS__": "\n".join(tarjetas) if tarjetas else
                        '    <p class="vacio">No se extrajo ningún video.</p>',
    }

    salida = HTML_TEMPLATE
    for marca, valor in reemplazos.items():
        salida = salida.replace(marca, valor)
    return salida


def save_html(data: dict[str, Any], path: Path) -> None:
    """Escribe la página HTML autocontenida."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_html(data), encoding="utf-8")
    print(f"HTML generado en: {path.resolve()}")


def save_txt_files(data: dict[str, Any], directory: Path) -> int:
    """Guarda un .txt por video con guión. Devuelve cuántos archivos escribió."""
    directory.mkdir(parents=True, exist_ok=True)
    written = 0
    for index, video in enumerate(data["videos"], start=1):
        if not video["guion"]:
            continue
        name = f"{index:02d}_{video['video_id']}.txt"
        body = (
            f"URL: {video['url']}\n"
            f"Publicado: {video['published_at'] or 'desconocido'}\n"
            f"Caption: {video['caption'] or ''}\n"
            f"{'-' * 60}\n\n"
            f"{video['guion']}\n"
        )
        (directory / name).write_text(body, encoding="utf-8")
        written += 1
    return written


def save_json(data: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nResultados guardados en: {path.resolve()}")


def write_outputs(data: dict[str, Any], args: argparse.Namespace) -> None:
    """Escribe todas las salidas solicitadas: JSON siempre, HTML y TXT si procede."""
    save_json(data, Path(args.out))

    if args.html:
        save_html(data, Path(args.html))

    if args.txt_dir:
        written = save_txt_files(data, Path(args.txt_dir))
        print(f"{written} archivo(s) .txt escritos en: {Path(args.txt_dir).resolve()}")


def print_summary(data: dict[str, Any]) -> None:
    """Imprime un resumen legible de lo obtenido."""
    videos = data.get("videos", [])
    con_guion = [v for v in videos if v.get("guion")]

    print("\n--- Resumen -------------------------------------------------------")
    print(f"Videos procesados : {len(videos)}")
    print(f"Con guión         : {len(con_guion)}")
    print(f"Sin guión         : {len(videos) - len(con_guion)}")
    if con_guion:
        print(f"Palabras totales  : {sum(v.get('palabras', 0) for v in con_guion)}")
    for video in videos:
        estado = (f"{video.get('palabras', 0)} palabras" if video.get("guion")
                  else video.get("guion_origen", "?"))
        print(f"  · {video.get('video_id')}: {estado}")
    print("-------------------------------------------------------------------")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extrae los guiones (transcripciones) de los últimos videos de un perfil de TikTok.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--url", default=DEFAULT_URL, help="URL del perfil de TikTok.")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="Cuántos videos recientes procesar.")
    parser.add_argument("--out", default=DEFAULT_OUTPUT, help="Archivo JSON de salida.")
    parser.add_argument("--txt-dir", default=None, metavar="DIR", help="Guarda además un .txt por guión.")
    parser.add_argument("--html", default="guiones.html", metavar="ARCHIVO",
                        help="Página HTML autocontenida con los guiones ('' para no generarla).")
    parser.add_argument("--from-json", default=None, metavar="ARCHIVO",
                        help="Regenera las salidas desde un JSON ya extraído, sin volver a scrapear.")
    parser.add_argument("--delay", type=float, default=2.5, help="Segundos entre acciones (con variación).")
    parser.add_argument("--max-scrolls", type=int, default=10, help="Máximo de scrolls para reunir los videos.")
    parser.add_argument("--headless", action="store_true", help="Sin ventana (por defecto el navegador es visible).")
    parser.add_argument("--browser-path", default=None, metavar="RUTA", help="Ruta a un Chromium concreto.")
    return parser


def main() -> int:
    args = build_parser().parse_args()

    print("=" * 68)
    print("Guiones de los últimos videos de un perfil de TikTok")

    # Modo sin red: reconstruye HTML/TXT a partir de un JSON extraído antes.
    if args.from_json:
        print(f"Fuente : {args.from_json} (sin volver a scrapear)")
        print("=" * 68)
        try:
            data = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"\nERROR: no se pudo leer el JSON de entrada: {exc}", file=sys.stderr)
            return 3
        write_outputs(data, args)
        print_summary(data)
        return 0

    print(f"Perfil : {args.url}")
    print(f"Videos : {args.limit}")
    print("=" * 68)

    try:
        data = scrape(args)

    except AccessBlocked as exc:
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

    write_outputs(data, args)
    print_summary(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())

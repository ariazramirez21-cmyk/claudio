# Guiones de los últimos videos de un perfil de TikTok

Script en Python que abre un Chromium real con Playwright, entra en un perfil
de TikTok **como lo haría cualquier visitante sin iniciar sesión**, y extrae el
**guión (la transcripción de lo que se dice)** de sus últimos videos.

## Qué se entiende aquí por "guión"

El texto hablado del video, no la descripción. TikTok genera subtítulos
automáticos (ASR) para buena parte de los videos y los publica como una pista
WebVTT enlazada desde la propia página pública del video. El script localiza esa
pista, la descarga y la convierte a texto corrido.

**Si un video no tiene subtítulos disponibles, se reporta como tal.** Nunca se
rellena con texto inventado: el campo `guion` queda en `null` y `guion_origen`
explica el motivo. La descripción/caption sí se guarda siempre, como referencia.

## Instalación

```bash
pip install -r requirements.txt
playwright install chromium
```

## Uso

```bash
# Últimos 10 videos de @grupoinevita, navegador visible
python tiktok_guiones.py

# Otro perfil, más videos, y un .txt por guión
python tiktok_guiones.py --url https://www.tiktok.com/@otro --limit 15 --txt-dir guiones/

# En un servidor sin pantalla
python tiktok_guiones.py --headless
```

### Opciones

| Opción | Por defecto | Descripción |
|---|---|---|
| `--url` | `https://www.tiktok.com/@grupoinevita` | Perfil a consultar |
| `--limit` | `10` | Cuántos videos recientes procesar |
| `--out` | `guiones.json` | Archivo JSON de salida |
| `--txt-dir` | — | Guarda además un `.txt` por guión |
| `--delay` | `2.5` | Segundos entre acciones, con variación aleatoria |
| `--max-scrolls` | `10` | Máximo de scrolls para reunir los videos |
| `--headless` | desactivado | Sin ventana (por defecto `headless=False`) |
| `--browser-path` | — | Ruta a un Chromium concreto |

## Detalle importante: qué son "los últimos 10"

TikTok muestra los videos **fijados (pinned)** al principio de la cuadrícula
aunque sean antiguos. El script los aparta y toma los 10 más nuevos de entre los
no fijados, cuyo orden en la cuadrícula sí es cronológico inverso. Después
ordena el resultado por la fecha real de publicación (`createTime`) de cada
video, así que el JSON sale de más reciente a más antiguo.

## Salida

```json
{
  "scraped_at": "2026-08-27T03:46:55+00:00",
  "profile_url": "https://www.tiktok.com/@grupoinevita",
  "status": "ok",
  "solicitados": 10,
  "videos": [
    {
      "video_id": "7412345678901234567",
      "url": "https://www.tiktok.com/@grupoinevita/video/7412345678901234567",
      "published_at": "2026-08-24T01:46:40+00:00",
      "caption": "Cómo montamos la campaña #marketing",
      "guion": "Hola, hoy os cuento cómo montamos la campaña...",
      "guion_origen": "subtitulos_automaticos",
      "idioma": "spa-ES",
      "palabras": 148
    }
  ],
  "notes": []
}
```

### Valores de `guion_origen`

| Valor | Significado |
|---|---|
| `subtitulos_automaticos` | Transcripción ASR generada por TikTok |
| `subtitulos_del_creador` | Subtítulos subidos por quien publicó el video |
| `video_sin_subtitulos` | El video no tiene ninguna pista disponible |
| `subtitulos_vacios` | Había pista, pero sin texto utilizable |
| `sin_datos_en_pagina` | La página no expuso los datos del video |
| `error_descarga_subtitulos_http_NNN` | La pista existía pero no se pudo descargar |

Si la pista viene marcada como traducción automática (`Source: MT`), se
descarta en favor del idioma original — el guión real, no una traducción.

## Límites deliberados

El script **no** inicia sesión, **no** accede a datos privados y **no** intenta
sortear restricciones. Si detecta un captcha, un muro de login obligatorio, un
rate limit (HTTP 429), un perfil inexistente o una cuenta privada, se detiene,
lo explica y escribe un JSON con `"status": "blocked"` y el motivo.

Tampoco usa parches de "stealth" ni anti-detección: se presenta como un Chromium
de escritorio normal y acepta la respuesta que el sitio decida dar.

> Sí cierra el modal *opcional* de "inicia sesión" que TikTok superpone a veces
> sobre contenido ya cargado. Eso no es evadir nada — el contenido ya está
> público debajo. Si el muro fuera obligatorio, la comprobación de bloqueos
> detiene el script antes.

Todas las acciones van espaciadas por un delay con variación aleatoria (2,5 s
por defecto), tanto en el scroll como entre videos. Súbelo antes que bajarlo.

### Códigos de salida

| Código | Significado |
|---|---|
| `0` | Éxito |
| `2` | Acceso bloqueado (login, captcha, rate limit, perfil no encontrado) |
| `3` | Error técnico (timeout, red, navegador no disponible) |

## Notas

- Los selectores dependen del `data-e2e` que usa TikTok en su HTML, y la pista
  de subtítulos del JSON que la página incrusta para hidratar su frontend
  (`__UNIVERSAL_DATA_FOR_REHYDRATION__`). Si TikTok cambia su maquetación habrá
  que ajustarlos.
- Las URLs de subtítulos son enlaces firmados que caducan; por eso se descargan
  en el momento, desde el propio contexto del navegador.
- Revisa los Términos de Servicio de TikTok y la normativa aplicable antes de
  usar los datos extraídos para cualquier fin.
- Una versión anterior de este repo extraía el perfil completo (seguidores,
  likes, lista de videos). Sigue disponible en el historial de git, en el commit
  `9704f08`.

# Scraper de perfil público de TikTok (Playwright)

Script en Python que abre un Chromium real con Playwright, carga un perfil de
TikTok **como lo haría cualquier visitante sin iniciar sesión**, y extrae solo
la información visible públicamente a un archivo JSON.

## Instalación

```bash
pip install -r requirements.txt
playwright install chromium
```

## Uso

```bash
# Perfil por defecto (@grupoinevita), navegador visible
python tiktok_profile_scraper.py

# Otro perfil, más scroll, salida propia
python tiktok_profile_scraper.py --url https://www.tiktok.com/@otro \
    --scrolls 10 --delay 3 --out otro.json

# Además, abrir los 5 primeros videos para leer likes/comentarios/compartidos
python tiktok_profile_scraper.py --video-details 5
```

### Opciones

| Opción | Por defecto | Descripción |
|---|---|---|
| `--url` | `https://www.tiktok.com/@grupoinevita` | Perfil a consultar |
| `--out` | `tiktok_profile.json` | Archivo JSON de salida |
| `--scrolls` | `6` | Máximo de scrolls para cargar más videos (`0` = sin scroll) |
| `--delay` | `2.5` | Segundos entre acciones, con variación aleatoria |
| `--video-details` | `0` | Abre los primeros N videos para leer sus contadores |
| `--headless` | desactivado | Ejecuta sin ventana (por defecto `headless=False`) |
| `--browser-path` | — | Ruta a un Chromium concreto, si no usas el de `playwright install` |

En un servidor sin pantalla, usa `--headless` o `xvfb-run -a python tiktok_profile_scraper.py`.

## Qué extrae

**Del perfil:** nombre de usuario (`@handle`), nombre para mostrar, biografía,
enlace de la bio, y los contadores de seguidores / seguidos / likes.

**De cada video de la cuadrícula:** posición, ID, URL, descripción, miniatura,
si está fijado, y reproducciones.

Cada contador se guarda en dos formas: `raw` (el texto tal cual aparece en
pantalla, p. ej. `"12,4K"`) y `value` (el entero equivalente, `12400`). El
valor en pantalla ya viene redondeado por TikTok, así que `raw` es el dato
realmente "visible" y `value` es una aproximación cómoda para ordenar o filtrar.

### Sobre likes / comentarios / compartidos por video

En la cuadrícula del perfil **TikTok solo muestra las reproducciones**. Los
likes, comentarios y compartidos no son visibles ahí: solo aparecen al abrir la
página de cada video. Por eso salen como `null` por defecto, y se rellenan si
pasas `--video-details N` (que abre esos N videos, respetando el delay entre
cada uno).

## Ejemplo de salida

```json
{
  "scraped_at": "2026-08-27T03:40:56+00:00",
  "profile_url": "https://www.tiktok.com/@grupoinevita",
  "status": "ok",
  "profile": {
    "username": "@grupoinevita",
    "display_name": "Grupo Inevita",
    "bio": "…",
    "stats": {
      "followers": { "raw": "12,4K", "value": 12400 },
      "following": { "raw": "32", "value": 32 },
      "likes":     { "raw": "1.2M", "value": 1200000 }
    }
  },
  "videos": [
    {
      "position": 1,
      "video_id": "7412345678901234567",
      "url": "https://www.tiktok.com/@grupoinevita/video/7412345678901234567",
      "description": "Primer video #hola",
      "views": { "raw": "45.2K", "value": 45200 },
      "likes": null, "comments": null, "shares": null
    }
  ],
  "notes": []
}
```

## Límites deliberados

El script **no** inicia sesión, **no** accede a datos privados y **no** intenta
sortear restricciones. Si detecta un captcha, un muro de login obligatorio, un
rate limit (HTTP 429), un perfil inexistente o una cuenta privada, se detiene,
lo explica y escribe un JSON con `"status": "blocked"` y el motivo.

Tampoco usa parches de "stealth" ni anti-detección: se presenta como un
Chromium de escritorio normal y acepta la respuesta que el sitio decida dar.

> Sí cierra el modal *opcional* de "inicia sesión" que TikTok superpone a veces
> sobre un perfil que ya cargó. Eso no es evadir nada — el contenido ya está
> público debajo, y cerrarlo es lo que hace cualquier visitante. Si el muro
> fuera obligatorio, la comprobación de bloqueos detiene el script antes.

### Códigos de salida

| Código | Significado |
|---|---|
| `0` | Éxito |
| `2` | Acceso bloqueado (login, captcha, rate limit, perfil no encontrado) |
| `3` | Error técnico (timeout, red, navegador no disponible) |

## Notas

- Los selectores dependen del `data-e2e` que usa TikTok en su HTML. Si cambian
  su maquetación habrá que ajustarlos; como respaldo, el script también lee el
  JSON que la propia página incrusta para hidratar su frontend.
- El ritmo por defecto (2,5 s con variación entre acciones) es intencionadamente
  pausado. Súbelo antes que bajarlo.
- Revisa los Términos de Servicio de TikTok y la normativa aplicable antes de
  usar los datos extraídos para cualquier fin.

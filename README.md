# Noticias diarias
`generar.py` lee los feeds de `fuentes.json`, agrupa, puntúa, resume con Gemini y escribe `docs/index.html` (GitHub Pages). Lo ejecuta `.github/workflows/diario.yml` cada mañana. Secret necesario: `GEMINI_API_KEY`.

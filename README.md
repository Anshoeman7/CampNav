# Penn State walking routes

Elevation-aware campus routing with lawn shortcuts and live CATA buses.
One Vercel project: static frontend in `public/`, FastAPI backend in `api/index.py`.

## Deploy
    npm install --global vercel@latest
    cd psu-nav
    vercel login          # first time only
    vercel --prod

## Run locally
    pip install -r requirements.txt uvicorn
    uvicorn api.index:app --reload      # http://127.0.0.1:8000 serves the site and /api

## More campus coverage
    python3 tools/graph_builder.py      # writes api/data/graph.json from OpenStreetMap
    vercel --prod                       # redeploy; the API prefers graph.json automatically

Lawn shortcuts: log them with `tools/digitizer.html`, paste into `api/data/lawn_shortcuts.json`
(replace the placeholder node ids with real ones from graph.json), then rebuild.
Data model notes are in `docs/SCHEMA.md`.

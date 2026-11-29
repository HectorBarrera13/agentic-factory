"""Regenera la copia recortada del catalogo models.dev que va en el repo
(`factory_app/drivers/catalog_snapshot.json`).

La copia es la base sin red: Studio la reemplaza por una cache local fresca cuando puede
descargarla (ver factory_app/model_catalog.py). Solo guarda los proveedores que referencia
algun driver (`Driver.catalog`) y los campos que la fabrica usa.

    python scripts/update_model_catalog.py            # descarga models.dev
    python scripts/update_model_catalog.py api.json   # desde un archivo ya descargado
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from factory_app import model_catalog  # noqa: E402


def main(argv: list[str]) -> int:
    if argv:
        raw = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    else:
        status, _headers, body = model_catalog._http_get(model_catalog.URL, {})
        if status != 200:
            print(f"models.dev respondio HTTP {status}", file=sys.stderr)
            return 1
        raw = json.loads(body)
    providers = model_catalog.trim(raw)
    payload = {"source": model_catalog.URL, "generated_at": time.strftime("%Y-%m-%d"),
               "providers": providers}
    model_catalog.SNAPSHOT.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8")
    counts = ", ".join(f"{p}: {len(v['models'])}" for p, v in providers.items())
    print(f"{model_catalog.SNAPSHOT} ({counts})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

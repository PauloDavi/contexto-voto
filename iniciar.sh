#!/usr/bin/env bash
# Inicia o Contexto de Voto (cria o ambiente na primeira vez).
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "Primeira execução: criando ambiente Python..."
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi
exec .venv/bin/python app.py "$@"

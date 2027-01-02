"""SPLICER: ponto de partida (o Render executa `gunicorn app:app`).

O código fica na pasta splicer/, um arquivo por assunto. Veja ESTRUTURA.md.
"""
from splicer.base import app, db  # noqa: F401

# A ordem importa: tabelas, funções comuns, preparo do banco e depois as telas.
from splicer import modelos, comum, banco  # noqa: F401,E402
from splicer import (  # noqa: F401,E402
    acesso,
    producao,
    lancamentos,
    mapas,
    configuracoes,
    financeiro,
    horas,
    camera,
    foto_auto,
    servicos,
    montagem,
    manutencao,
)

if __name__ == "__main__":
    app.run(debug=True)

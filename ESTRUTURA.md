# Estrutura do SPLICER

O Render executa `gunicorn app:app`. O `app.py` só junta as partes; o código fica em `splicer/`.

| Arquivo | O que tem |
|---|---|
| `splicer/base.py` | Início do sistema: cria o app, liga o banco, arquivos fixos (js/css), fotos e Cloudflare R2. |
| `splicer/modelos.py` | Tabelas do banco de dados. Mudou uma coluna aqui? Veja também banco.py. |
| `splicer/comum.py` | Funções usadas por mais de uma tela: preços, permissões, histórico, mapas e regras de acesso. |
| `splicer/banco.py` | Prepara o banco quando o sistema liga: cria tabelas e colunas que faltam. Nunca apaga dados. |
| `splicer/acesso.py` | Login, usuários, histórico de acesso, escolha do visual e arquivos do app de celular. |
| `splicer/producao.py` | Início, tela Produção e exportações dela (PDF, Excel, fotos em zip). |
| `splicer/lancamentos.py` | Lançar, editar, ver e excluir caixas, e as fotos delas. |
| `splicer/mapas.py` | Mapas: pins, subidas, testes, importações, cabos e fibras erradas. |
| `splicer/configuracoes.py` | Configurações: empresas, projetos, preços, dispositivos e acesso aos mapas. |
| `splicer/financeiro.py` | Invoices, payroll, despesas, preços por splicer e relatório do dono. |
| `splicer/horas.py` | Lançamento de horas. |
| `splicer/camera.py` | Link da câmera do celular. |
| `splicer/foto_auto.py` | Foto Auto: lançamento lendo as fotos com IA. |
| `splicer/servicos.py` | Códigos de serviço e relatórios de serviço, Summit e produção. |
| `splicer/montagem.py` | Montagem de caixas: montador, listas, material e relatórios. |
| `splicer/manutencao.py` | Backup, cópia das fotos e correções em lote. Só para admin. |

Outras pastas: `templates/` (telas; `base_novo.html` e `base_antigo.html` são os dois visuais) e `static/` (css, js, ícones).

## Regras

- **Ordem das camadas:** `base`, `modelos`, `comum`, `banco` e depois as telas. Cada arquivo só importa dos anteriores. Função usada por duas telas vai para `comum.py`.
- **Banco:** só criar tabela ou coluna, nunca apagar. Coluna nova entra em `modelos.py` e em `banco.py`.
- **Arquivos js/css:** a versão no endereço é automática (`url_for('static', ...)`); não precisa de `?v=`.
- **Rotas de manutenção sem botão na tela:** ficam em `manutencao.py` e `mapas.py` (correções em lote). São usadas de propósito; não remover.
- **Publicar:** anotar a versão em `VERSION_DEPLOY.txt` e enviar para `main`.
- **Banco local de teste:** sem `DATABASE_URL`, usa `instance/data.db`, que não vai para o repositório.

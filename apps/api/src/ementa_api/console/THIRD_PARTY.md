# Arquivos de terceiros no console

O console não tem etapa de build (ADR 0012): estes arquivos estão copiados no repositório como
foram publicados, só com a quebra de linha final que o pre-commit exige no `htmx.min.js` e nos
`.svg`, e são servidos pela própria API em `/console/static`.

| Arquivo | Origem | Versão | Licença |
|---|---|---|---|
| `static/htmx.min.js` | `htmx.org`, `dist/htmx.min.js` | 2.0.11 | 0BSD (não exige aviso) |
| `static/fonts/ibm-plex-*.woff2` | IBM Plex Sans e IBM Plex Serif, pacotes `@fontsource`, subconjunto latin | 5.3.1 | SIL OFL 1.1, em `static/fonts/OFL.txt` |
| `static/icons/*.svg` | `@phosphor-icons/core`, `assets/regular` | 2.1.1 | MIT, em `static/icons/LICENSE` |

Para atualizar, troque o arquivo pelo da versão nova, confira o hash contra o pacote publicado
antes de rodar o pre-commit e mude a versão nesta tabela. Os ícones entram no HTML pela função `icon()` do console, que
acrescenta `class="icon"` e `aria-hidden`; um ícone novo é só mais um `.svg` nesta pasta.

# instagram-saver (`instasaver`)

CLI em Python para baixar posts, reels, vídeos, carrosséis e perfis do Instagram de forma automática e idempotente.

Usa `gallery-dl` como motor principal e `yt-dlp` como fallback automático para vídeos e reels quando necessário.

## Instalação

Requer Python 3.10 ou superior e **FFmpeg** (necessário para unir vídeo e áudio DASH em um único `.mp4` com som).

No Windows, instale o FFmpeg via WinGet:

```powershell
winget install Gyan.FFmpeg
```

O `instasaver` procura o `ffmpeg` no `PATH` e também no atalho padrão do WinGet (`%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe`). Sem o FFmpeg, o download usa o formato já combinado disponível e registra um aviso no relatório.

Recomenda-se instalar o projeto em um ambiente virtual local (`.venv`):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
```

Para rodar os testes de desenvolvimento:

```powershell
pip install -e ".[dev]"
pytest
```

## Como obter o cookies.txt (opcional)

Posts públicos podem funcionar sem login, mas conteúdos restritos ou múltiplos downloads podem exigir sessão autenticada.

1. Use uma conta **SECUNDÁRIA** do Instagram, nunca a principal (risco de bloqueio da conta).
2. No Chrome/Edge, entre em `instagram.com` com essa conta.
3. Instale uma extensão open-source de exportação de cookies (ex.: "Get cookies.txt LOCALLY"); confira publicador e permissões antes de instalar. Esta é decisão do usuário.
4. Com a aba do `instagram.com` aberta, clique na extensão e exporte em formato Netscape; salve como `cookies.txt` fora da pasta do projeto (ex.: Documentos).
5. Na interface web, clique em **Escolher arquivo…** e selecione o `cookies.txt` (ou passe via `--cookies <caminho>` no CLI).
6. **Aviso:** o arquivo dá acesso à sessão logada. Não compartilhe, não envie por chat, não versione no git; apague ao terminar e saia da conta ou revogue a sessão se vazar.
7. Se o download falhar com "login required", exporte de novo (a sessão expira).

## Exemplos de uso

Baixar um único post ou reel:

```powershell
instasaver https://www.instagram.com/reel/CODIGO/
```

Baixar vários links combinados:

```powershell
instasaver https://www.instagram.com/p/POST1/ https://www.instagram.com/reel/REEL2/
```

Baixar a partir de um arquivo `links.txt` (um link por linha; linhas vazias e comentários `#` são ignorados e duplicados são removidos):

```powershell
instasaver -f links.txt
```

Baixar um perfil inteiro usando cookies e diretório de saída customizado:

```powershell
instasaver https://www.instagram.com/nome_do_perfil/ --cookies cookies.txt -o meu_backup
```

Executar via módulo Python e ajustar pausa/tentativas:

```powershell
python -m instasaver -f links.txt --sleep 5 --retries 2
```

### Saída e idempotência

- Na pasta de saída (`downloads/` por padrão, ou via `-o/--output`), ficam apenas as mídias baixadas:
  - Post/reel com 1 mídia: `<saída>/<shortcode>.<ext>` (ex.: `downloads/Dg05EApnySs.mp4`).
  - Carrossel (várias mídias): subpasta `<saída>/<shortcode>/` com os arquivos `<shortcode>_01.<ext>`, `<shortcode>_02.<ext>`, ...
- Arquivos de controle (`.gallery-dl-archive.sqlite3`, `.ytdlp-archive.txt`, `.instasaver_archive.txt` e `relatorio.txt`) ficam isolados em `<saída>/_controle/` (archives antigos na raiz são migrados automaticamente para `_controle/`).
- Arquivos existentes não são sobrescritos.
- Ao final de cada execução, um resumo é impresso no terminal e salvo em `downloads/_controle/relatorio.txt`.
- O comando é idempotente: rodar novamente com os mesmos links pula o que já foi baixado.

## Interface web

Para usar a interface web local (`http://127.0.0.1:8000`) sem depender da linha de comando:

```powershell
instasaver-web
```

Ou via módulo Python (com opções de porta e sem abrir o navegador automaticamente):

```powershell
python -m instasaver.web --port 8000 --no-browser
```

Na página, cole os links (um por linha) ou clique em **Carregar arquivo .txt**, ajuste pasta de saída, cookies opcionais, pausa e tentativas, e clique em **Baixar**. O servidor escuta apenas em `127.0.0.1` com validação de `Host` e token anti-CSRF.

## Aviso de direitos

O conteúdo baixado pertence ao respectivo órgão público ou titular dos direitos autorais. Caso utilize os materiais em portfólio pessoal, faça isso apenas com autorização expressa e respeitando os créditos e termos aplicáveis.

## Licença

MIT — veja [LICENSE](LICENSE).

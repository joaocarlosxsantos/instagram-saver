# instagram-saver (`instasaver`)

CLI em Python para baixar posts, reels, vídeos, carrosséis e perfis do Instagram de forma automática e idempotente.

Usa `gallery-dl` como motor principal e `yt-dlp` como fallback automático para vídeos e reels quando necessário.

## Instalação

Requer Python 3.10 ou superior. Recomenda-se instalar em um ambiente virtual local (`.venv`):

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

## Como exportar cookies (opcional)

Posts públicos podem funcionar sem login, mas conteúdos restritos ou múltiplos downloads podem exigir sessão autenticada.

1. Instale a extensão **"Get cookies.txt LOCALLY"** no seu navegador (Chrome/Edge/Firefox).
2. **Recomendado:** use uma **conta secundária** do Instagram (não a conta pessoal principal) para reduzir risco de bloqueio.
3. Faça login no Instagram, abra a extensão e exporte os cookies no formato Netscape (`cookies.txt`).
4. Passe o arquivo via `--cookies cookies.txt`.
5. **Segurança:** apague o arquivo `cookies.txt` assim que terminar os downloads. Nunca compartilhe nem versione esse arquivo (ele já está listado no `.gitignore`).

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

- Os arquivos são salvos em `downloads/<usuario>/<shortcode>/` (ou no diretório passado via `-o/--output`), com numeração para carrosséis.
- Ao final de cada execução, um resumo é impresso no terminal e salvo em `downloads/relatorio.txt`.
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

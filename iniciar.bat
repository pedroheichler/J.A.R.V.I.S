@echo off
REM ============================================================
REM  Atalho para ligar o assistente com dois cliques.
REM
REM  Para ter um icone bonito na area de trabalho:
REM    1. clique com o botao direito neste arquivo
REM    2. "Enviar para" -> "Area de trabalho (criar atalho)"
REM    3. no atalho criado: botao direito -> Propriedades
REM    4. "Alterar icone" e escolha um .ico
REM ============================================================

REM %~dp0 = a pasta onde este arquivo esta.
REM Sem isso, clicar duas vezes rodaria a partir da pasta errada
REM e o config.json nao seria encontrado.
cd /d "%~dp0"

title Jarvis
chcp 65001 >nul 2>&1

REM Se este arquivo foi COPIADO para fora da pasta do projeto, o jarvis.py
REM nao vai estar do lado dele. Avisa direito em vez de deixar o Python
REM soltar um "No such file or directory" que nao explica nada.
if not exist "jarvis.py" (
    echo.
    echo ============================================================
    echo  Este atalho esta na pasta errada.
    echo.
    echo  Ele precisa ficar JUNTO do jarvis.py, na pasta do projeto.
    echo  Pasta atual: %CD%
    echo.
    echo  Para ter um icone na area de trabalho, NAO copie este
    echo  arquivo. Va ate a pasta do projeto, clique com o botao
    echo  direito no iniciar.bat e escolha:
    echo.
    echo      Enviar para  ^>  Area de trabalho ^(criar atalho^)
    echo.
    echo  O atalho aponta de volta para o original, e ai funciona.
    echo ============================================================
    echo.
    pause
    exit /b 1
)

python jarvis.py

REM Se saiu com erro, segura a janela aberta para dar tempo de ler.
REM Sem isso, o terminal fecha na hora e o erro some.
if errorlevel 1 (
    echo.
    echo ============================================================
    echo  O assistente encerrou com erro. A mensagem esta acima.
    echo ============================================================
    pause
)

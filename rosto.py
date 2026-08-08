"""
ROSTO DA DELTA
==============

Desenha um rosto que reage à emoção de cada resposta.

O visual imita um display OLED: uma cor só sobre fundo escuro, dentro de uma
moldura circular. É de propósito — quando o ESP32 chegar, o mesmo desenho vai
pra tela pequena praticamente sem mudança.

Uso:
    python rosto.py            mostra o rosto numa janela, ciclando as emoções
    python rosto.py --amostra  salva um PNG com todas as expressões lado a lado

Para usar junto do assistente, o jarvis.py chama mostrar(emocao, estado).
"""
import math
import os
import sys

from PIL import Image, ImageDraw

# Paleta do OLED: um tom só, aceso ou apagado.
# O ciano puro e saturado estoura na tela — cansa o olho e some o desenho no
# brilho. Este é mais dessaturado e escuro, ainda com cara de display.
FUNDO = (8, 11, 14)
LINHA = (86, 156, 178)      # ciano apagado
FRACO = (26, 46, 55)        # o mesmo tom quase apagado, para a moldura

# Para trocar a cor, mexa só aqui. Alguns tons que funcionam:
#   âmbar de terminal antigo ... (198, 148, 62)
#   verde de fósforo .......... (108, 178, 116)
#   branco frio ............... (172, 182, 196)
#   rosa ...................... (196, 122, 156)

TAMANHO = 400
ESCALA = 3                  # desenha grande e reduz: bordas suaves


def _pontos_olho(cx, cy, larg, alt, tipo):
    """Devolve a caixa do olho conforme o tipo de expressão."""
    return [cx - larg, cy - alt, cx + larg, cy + alt]


def desenhar(emocao: str = "neutro", estado: str = "parado",
             tamanho: int = TAMANHO) -> Image.Image:
    """
    Desenha o rosto e devolve a imagem.

    emocao: neutro, animado, ironico, calmo, serio
    estado: parado, ouvindo, pensando, falando
    """
    N = tamanho * ESCALA
    img = Image.new("RGB", (N, N), FUNDO)
    d = ImageDraw.Draw(img)

    def e(v):
        return int(v * N / 400)   # coordenadas pensadas em 400px

    cx, cy = N // 2, N // 2

    # ---------------------------------------------------------------- moldura
    d.ellipse([e(8), e(8), N - e(8), N - e(8)], outline=FRACO, width=e(2))
    d.ellipse([e(18), e(18), N - e(18), N - e(18)], outline=LINHA, width=e(2))

    # ---------------------------------------------------------------- olhos
    olho_y = cy - e(24)
    dist = e(74)          # distância do centro até cada olho
    larg, alt = e(38), e(44)

    if emocao == "animado":
        # olhos em arco, tipo ^ ^
        for lado in (-1, 1):
            ox = cx + lado * dist
            d.arc([ox - larg, olho_y - e(6), ox + larg, olho_y + alt + e(20)],
                  start=200, end=340, fill=LINHA, width=e(6))
    elif emocao == "calmo":
        # olhos quase fechados: duas linhas curvas
        for lado in (-1, 1):
            ox = cx + lado * dist
            d.arc([ox - larg, olho_y - e(18), ox + larg, olho_y + e(30)],
                  start=20, end=160, fill=LINHA, width=e(7))
    else:
        # olhos abertos. Ouvindo: arregalados E pupila dilatada — só aumentar
        # o contorno deixava esse estado quase igual ao neutro.
        crescer = e(12) if estado == "ouvindo" else 0
        for lado in (-1, 1):
            ox = cx + lado * dist
            caixa = [ox - larg - crescer, olho_y - alt - crescer,
                     ox + larg + crescer, olho_y + alt + crescer]
            d.ellipse(caixa, outline=LINHA, width=e(6))

            # pupila — desvia pro lado quando está pensando
            desvio = e(14) if estado == "pensando" else 0
            pr = e(22) if estado == "ouvindo" else e(15)
            d.ellipse([ox + desvio - pr, olho_y - pr - e(4),
                       ox + desvio + pr, olho_y + pr - e(4)], fill=LINHA)

            # brilho, que dá vida ao olhar
            br = e(6)
            d.ellipse([ox + desvio - br + e(7), olho_y - br - e(15),
                       ox + desvio + br + e(7), olho_y + br - e(15)],
                      fill=FUNDO)

    # ---------------------------------------------------------------- sobrancelhas
    # Arco, não linha reta: barra reta parece traço solto, não sobrancelha.
    sob_y = olho_y - alt - e(26)
    for lado in (-1, 1):
        ox = cx + lado * dist

        # (deslocamento vertical, inclinação da ponta interna)
        if emocao == "ironico":
            desl, inc = (-e(26), e(14)) if lado == 1 else (0, 0)
        elif emocao == "serio":
            desl, inc = e(12), -e(26)      # franzidas para dentro: tensão
        elif emocao == "animado":
            desl, inc = -e(14), e(10)      # levantadas: abertura
        elif estado == "ouvindo":
            desl, inc = -e(20), e(6)       # atenção
        else:
            desl, inc = 0, 0

        interno = ox - lado * e(44)
        externo = ox + lado * e(40)
        meio_x = (interno + externo) // 2
        d.line(
            [(interno, sob_y + desl + inc),
             (meio_x, sob_y + desl - e(9)),
             (externo, sob_y + desl + e(4))],
            fill=LINHA, width=e(6), joint="curve",
        )

    # ---------------------------------------------------------------- boca
    # Maior que na primeira versão: boca pequena demais deixava o rosto
    # com cara de tímido em todas as expressões.
    boca_y = cy + e(92)
    if estado == "falando":
        d.ellipse([cx - e(44), boca_y - e(34), cx + e(44), boca_y + e(34)],
                  outline=LINHA, width=e(7))
    elif emocao == "animado":
        d.arc([cx - e(78), boca_y - e(62), cx + e(78), boca_y + e(46)],
              start=12, end=168, fill=LINHA, width=e(6))
    elif emocao == "ironico":
        # meio sorriso: sobe só de um lado
        d.arc([cx - e(16), boca_y - e(52), cx + e(84), boca_y + e(30)],
              start=18, end=152, fill=LINHA, width=e(7))
    elif emocao == "serio":
        d.line([cx - e(52), boca_y, cx + e(52), boca_y], fill=LINHA, width=e(7))
    elif emocao == "calmo":
        d.arc([cx - e(52), boca_y - e(40), cx + e(52), boca_y + e(24)],
              start=18, end=162, fill=LINHA, width=e(6))
    else:  # neutro
        d.arc([cx - e(62), boca_y - e(46), cx + e(62), boca_y + e(30)],
              start=22, end=158, fill=LINHA, width=e(7))

    return img.resize((tamanho, tamanho), Image.LANCZOS)


EMOCOES = ("neutro", "animado", "ironico", "calmo", "serio")
ESTADOS = ("parado", "ouvindo", "pensando", "falando")


def folha_de_amostra(destino: str) -> None:
    """Junta todas as expressões num PNG só, para conferir o desenho."""
    T = 260
    colunas = [(e, "parado") for e in EMOCOES] + \
              [("neutro", s) for s in ESTADOS[1:]]
    largura = T * len(colunas)
    folha = Image.new("RGB", (largura, T), FUNDO)
    for i, (emo, est) in enumerate(colunas):
        folha.paste(desenhar(emo, est, T), (i * T, 0))
    folha.save(destino)
    print(f"salvo: {destino}")
    print("ordem:", ", ".join(f"{e}/{s}" for e, s in colunas))


# =============================================================================
# JANELA AO VIVO
# =============================================================================
# O tkinter não é seguro entre threads: toda chamada dele tem que sair da
# mesma thread que criou a janela. Por isso o assistente não desenha nada —
# ele só deixa o estado desejado numa fila, e a janela lê essa fila sozinha.

import queue
import random
import threading
import time

_pedidos: queue.Queue = queue.Queue()
_ligada = [False]

# Piscar é o que separa "desenho de um rosto" de "rosto vivo". Sem isso a
# imagem parece congelada mesmo mudando de expressão.
INTERVALO_PISCADA = (2.5, 6.0)   # segundos entre piscadas, sorteado
DURACAO_PISCADA = 0.13


def mostrar(emocao: str = "neutro", estado: str = "parado") -> None:
    """Pede uma expressão. Não faz nada se a janela não estiver aberta."""
    if _ligada[0]:
        _pedidos.put((emocao, estado))


def _janela(tamanho: int, sempre_visivel: bool) -> None:
    import tkinter as tk
    from PIL import ImageTk

    raiz = tk.Tk()
    raiz.title("Delta")
    raiz.configure(bg="#06090e")
    raiz.resizable(False, False)
    if sempre_visivel:
        raiz.attributes("-topmost", True)

    etiqueta = tk.Label(raiz, bd=0, highlightthickness=0, bg="#06090e")
    etiqueta.pack()

    atual = {"emocao": "neutro", "estado": "parado"}
    piscando = [False]
    proxima_piscada = [time.time() + random.uniform(*INTERVALO_PISCADA)]
    cache = {}

    def desenhar_agora():
        # Piscar reusa a expressão "calmo", que já é de olhos fechados
        emo = "calmo" if piscando[0] else atual["emocao"]
        chave = (emo, atual["estado"])
        if chave not in cache:
            cache[chave] = ImageTk.PhotoImage(desenhar(emo, atual["estado"], tamanho))
        etiqueta.configure(image=cache[chave])

    def laco():
        mudou = False

        while True:
            try:
                atual["emocao"], atual["estado"] = _pedidos.get_nowait()
                mudou = True
            except queue.Empty:
                break

        agora = time.time()
        if piscando[0] and agora >= proxima_piscada[0] + DURACAO_PISCADA:
            piscando[0] = False
            proxima_piscada[0] = agora + random.uniform(*INTERVALO_PISCADA)
            mudou = True
        elif not piscando[0] and agora >= proxima_piscada[0]:
            # não pisca de olhos já fechados
            if atual["emocao"] not in ("calmo", "animado"):
                piscando[0] = True
                mudou = True
            else:
                proxima_piscada[0] = agora + random.uniform(*INTERVALO_PISCADA)

        if mudou:
            desenhar_agora()
        raiz.after(60, laco)

    desenhar_agora()
    laco()
    raiz.mainloop()
    _ligada[0] = False


def iniciar(tamanho: int = 260, sempre_visivel: bool = True) -> bool:
    """
    Abre a janela do rosto numa thread própria.

    Devolve False se não deu (sem ambiente gráfico, por exemplo) — nesse caso
    o assistente segue funcionando normalmente, só sem cara.
    """
    if _ligada[0]:
        return True
    try:
        import tkinter  # noqa: F401
        from PIL import ImageTk  # noqa: F401
    except Exception as e:
        print(f"[AVISO] Rosto desativado: {e}")
        return False

    _ligada[0] = True
    threading.Thread(target=_janela, args=(tamanho, sempre_visivel),
                     daemon=True).start()
    return True


if __name__ == "__main__":
    if "--amostra" in sys.argv:
        folha_de_amostra(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "rosto_amostra.png"))
    else:
        # Demonstração: cicla pelas expressões para ver como ficam animadas
        if not iniciar():
            sys.exit(1)
        print("Ciclando as expressões. Feche a janela ou Ctrl+C para sair.")
        combinacoes = [(e, "parado") for e in EMOCOES] + \
                      [("neutro", s) for s in ESTADOS[1:]]
        try:
            while True:
                for emo, est in combinacoes:
                    print(f"  {emo} / {est}")
                    mostrar(emo, est)
                    time.sleep(2.2)
        except KeyboardInterrupt:
            print("\nCancelado.")

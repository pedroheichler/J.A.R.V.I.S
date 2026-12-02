"""
JARVIS - Assistente de Desktop Pessoal
======================================

COMO FUNCIONA (arquitetura):
  1. Jarvis ouve você pelo microfone (ou lê do teclado)
  2. Manda o comando pro Claude (claude-haiku-4-5) junto com o histórico
     da conversa e a lista de ferramentas disponíveis
  3. Claude decide sozinho quais ferramentas chamar — e pode chamar mais
     de uma no mesmo pedido
  4. O tool_runner do SDK executa as funções e devolve os resultados
  5. Claude compõe a resposta final, que o Jarvis fala em voz alta

Por que ferramentas (tool use)? Porque o schema de cada função é gerado
e validado pelo SDK. Não existe "JSON inválido" pra tratar, e adicionar
uma capacidade nova é só escrever mais uma função com @beta_tool.
"""

# =============================================================================
# IMPORTS — cada biblioteca tem uma função específica
# =============================================================================
import os           # lê variáveis de ambiente (ANTHROPIC_API_KEY)
from dotenv import load_dotenv
load_dotenv()      # carrega o arquivo .env automaticamente
import json         # parse do JSON que o Claude retorna
import webbrowser   # abre URLs no navegador padrão
import subprocess   # abre programas do sistema (chrome, calc, etc.)
import sys          # exit() para encerrar o programa
import platform     # informa ao modelo em que sistema ele está rodando
import ctypes       # teclas de mídia e bloqueio de tela do Windows
import re           # limpeza do HTML nas páginas lidas da web
import threading    # roda detecção de palma em paralelo com o loop principal
import time         # controla intervalo entre palmas
import queue        # fila thread-safe para comunicar palma → ação
import random       # varia a saudação de abertura
from collections import deque  # buffer curto do áudio anterior à fala
from difflib import SequenceMatcher  # compara nomes que o microfone errou

import anthropic    # SDK oficial da Anthropic — acessa o Claude
# beta_tool: transforma uma função Python normal em ferramenta que o Claude
# pode chamar. O schema é gerado sozinho a partir da assinatura e do docstring.
from anthropic import beta_tool

# SpeechRecognition: captura áudio do microfone e converte em texto
# Internamente usa a Google Speech API (gratuita para uso básico)
import speech_recognition as sr

# sounddevice + scipy: captura áudio do microfone (alternativa ao pyaudio)
# pyaudio não tem wheel pré-compilado para Python 3.14, então usamos sounddevice
import sounddevice as sd
import numpy as np
import scipy.io.wavfile as wav
import io

# pyttsx3: fallback de voz offline
import pyttsx3

# Fish Audio: TTS com voz clonada
import fish_audio_sdk as fish

# edge-tts: fallback gratuito
import edge_tts
import asyncio

# miniaudio: decodifica o MP3 do Edge TTS para PCM, em Python puro.
# Sem ele seria preciso um player externo (ffmpeg, mpg123, Windows Media
# Player), que é o que amarrava o Jarvis ao Windows.
import miniaudio

# rosto: a janela com a cara dela. Se falhar, o assistente roda sem ela.
import rosto

# urllib.parse: codifica strings para URLs (ex: "inteligência artificial"
# vira "intelig%C3%AAncia+artificial" para funcionar numa URL)
from urllib.parse import quote_plus, unquote
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import urllib.request
from supabase import create_client


# =============================================================================
# CONFIGURAÇÃO INICIAL
# =============================================================================

# Lê a chave da Anthropic de variável de ambiente — NUNCA coloca no código!
# Para configurar: set ANTHROPIC_API_KEY=sk-ant-... (Windows)
#                  export ANTHROPIC_API_KEY=sk-ant-... (Linux/Mac)
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
if not ANTHROPIC_API_KEY:
    print("ERRO: variável de ambiente ANTHROPIC_API_KEY não encontrada.")
    print("Configure com: set ANTHROPIC_API_KEY=sua-chave-aqui")
    sys.exit(1)

# Cria o cliente da Anthropic uma vez só — reutilizado em todas as chamadas
client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

# Fish Audio — as vozes ficam no config.json (ver logo abaixo de CONFIG)
FISH_AUDIO_API_KEY = os.environ.get("FISH_AUDIO_API_KEY")
fish_client = fish.Session(FISH_AUDIO_API_KEY) if FISH_AUDIO_API_KEY else None

# Supabase — integração com Kronos
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY")
SUPABASE_USER_ID = os.environ.get("SUPABASE_USER_ID")
# Service key bypassa o RLS — necessário para leitura server-side
supabase_client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY) if SUPABASE_URL and SUPABASE_SERVICE_KEY else None

# Event que sinaliza quando Jarvis está falando — pausa detecção de palma
# threading.Event é thread-safe, ao contrário de uma variável bool simples
jarvis_falando = threading.Event()

# Última frase que o Jarvis falou. O microfone e o alto-falante estão na mesma
# sala, então ele escuta a própria voz. Sem isso, uma resposta que contenha
# "Jarvis" reativa a palavra de ativação e o assistente entra em loop
# conversando sozinho. Ver parece_eco().
ultima_fala = ""

# -----------------------------------------------------------------------------
# MEMÓRIA DE CONVERSA
# -----------------------------------------------------------------------------
# A API da Anthropic é SEM ESTADO: ela não guarda nada entre chamadas.
# Quem lembra do passado é o nosso código — mandando o histórico junto
# a cada requisição.
#
# Formato: [{"role": "user", ...}, {"role": "assistant", ...}, ...]
# sempre alternando e SEMPRE começando com "user" (a API exige isso).
#
# É isso que faz funcionar:
#   "Abre o Kronos no VSCode"  →  {"action": "open_folder", "folder": "kronos"}
#   "Agora pesquisa no Google" →  Claude sabe que "agora" se refere ao Kronos
historico: list[dict] = []

# Quantas trocas (pergunta + resposta) manter na memória.
# Cada troca são ~50 tokens, então 10 trocas ≈ 500 tokens por chamada —
# irrelevante no custo, mas suficiente pra manter o contexto de uma conversa.
MAX_TROCAS = 10

# Inicializa o motor de voz pyttsx3 como fallback
engine = pyttsx3.init()
engine.setProperty("rate", 150)

# Inicializa o reconhecedor de voz
recognizer = sr.Recognizer()
# energy_threshold: sensibilidade do microfone (100-4000, padrão=300)
# Quanto menor, mais sensível — capta sons mais baixos mas também ruído
recognizer.energy_threshold = 300
# dynamic_energy_threshold: ajusta automaticamente pro ambiente
recognizer.dynamic_energy_threshold = True


# =============================================================================
# CONFIGURAÇÃO (config.json)
# =============================================================================
# Aplicativos, projetos e preferências ficam num arquivo à parte, e não no
# código. Três motivos:
#
#   1. Cadastrar um app novo não exige mexer em Python
#   2. Seus caminhos de pasta não vão parar no GitHub (config.json está no
#      .gitignore; o que o repositório carrega é o config.example.json)
#   3. Cada app tem UM nome de verdade e uma lista de apelidos. Antes o
#      apelido era outra entrada do dicionário, e o Jarvis lia a lista em voz
#      alta com tudo duplicado: "calc, calculadora, explorador, explorador de
#      arquivos..."

def carregar_config() -> dict:
    """
    Lê o config.json. Se não existir, cai no config.example.json.

    O programa continua funcionando sem configuração nenhuma — só fica sem
    abrir apps e pastas. Um JSON quebrado avisa e segue, em vez de derrubar
    o Jarvis na inicialização.
    """
    pasta = os.path.dirname(os.path.abspath(__file__))
    real = os.path.join(pasta, "config.json")
    exemplo = os.path.join(pasta, "config.example.json")

    caminho = real
    if not os.path.exists(real):
        if not os.path.exists(exemplo):
            print("[AVISO] Sem config.json — abrir apps e pastas ficará desativado.")
            return {}
        print("[AVISO] config.json não encontrado, usando config.example.json.")
        print("        Copie para config.json e ajuste com os seus caminhos.")
        caminho = exemplo

    try:
        with open(caminho, encoding="utf-8") as arquivo:
            return json.load(arquivo)
    except json.JSONDecodeError as e:
        print(f"[ERRO] {os.path.basename(caminho)} tem JSON inválido: {e}")
        print("       Abrir apps e pastas ficará desativado.")
        return {}


def montar_mapa(itens: dict) -> tuple[dict, list[str]]:
    """
    Transforma a seção do config em duas coisas:

      mapa  — todo nome e apelido apontando pro caminho (para a busca)
      nomes — só os nomes de verdade, ordenados (para o Claude ler)

    Aceita as duas formas no JSON:
        "calculadora": "calc"
        "calculadora": {"caminho": "calc", "apelidos": ["calc"]}

    O caminho pode ser uma LISTA quando o programa precisa de argumentos.
    O Valorant, por exemplo, não abre sozinho: quem abre é o Riot Client,
    e é preciso dizer a ele qual jogo lançar.
        "caminho": ["...\\RiotClientServices.exe",
                    "--launch-product=valorant", "--launch-patchline=live"]
    """
    mapa: dict[str, str | list[str]] = {}
    nomes: list[str] = []

    for nome, dados in itens.items():
        caminho = dados.get("caminho", "") if isinstance(dados, dict) else dados
        if not caminho:
            continue

        mapa[nome.lower()] = caminho
        nomes.append(nome)

        if isinstance(dados, dict):
            for apelido in dados.get("apelidos", []):
                mapa[apelido.lower()] = caminho

    return mapa, sorted(nomes)


def procurar_cadastrado(pedido: str, mapa: dict):
    """
    Acha um item cadastrado, tolerando apelido e erro de reconhecimento.

    O modelo só enxerga os NOMES oficiais na lista — os apelidos ficam
    escondidos para não poluir o que ele lê em voz alta. Só que aí, quando o
    senhor diz "vava", ele às vezes deduz que é o Valorant e às vezes desiste.

    Aqui a busca é feita em duas etapas: primeiro o nome exato (cobre os
    apelidos cadastrados), depois por semelhança (cobre o que o microfone
    entendeu torto e o que ninguém cadastrou).

    Devolve (o que abrir, o nome que casou) ou (None, "").
    """
    procurado = " ".join(pedido.lower().split())

    exato = mapa.get(procurado)
    if exato:
        return exato, procurado

    melhor, nota_melhor = "", 0.0
    for chave in mapa:
        nota = SequenceMatcher(None, procurado, chave).ratio()
        if nota > nota_melhor:
            melhor, nota_melhor = chave, nota

    # 0.7 é alto o bastante para "balorant" casar com "valorant" e baixo o
    # bastante para "photoshop" não casar com nada.
    if nota_melhor >= 0.7:
        return mapa[melhor], melhor

    return None, ""


CONFIG = carregar_config()

# APPS/PASTAS incluem os apelidos — é por onde a busca acontece.
# NOMES_* têm só os nomes de verdade — é o que o Claude recebe e fala.
APPS, NOMES_APPS = montar_mapa(CONFIG.get("aplicativos", {}))
PASTAS, NOMES_PASTAS = montar_mapa(CONFIG.get("projetos", {}))

# Cidade usada na consulta de clima do "bom dia" e no contexto do modelo
CIDADE_CLIMA = CONFIG.get("cidade_clima", "Goiania")

# Como o assistente se refere ao dono da casa
NOME_USUARIO = CONFIG.get("nome_usuario", "senhor")

# Modelo e esforço de raciocínio — configuráveis porque são o botão de
# ajuste entre inteligência, velocidade e custo. Ver processar_comando().
MODELO = CONFIG.get("modelo", "claude-sonnet-5")
ESFORCO = CONFIG.get("esforco", "low")

# Só os modelos da geração 5 aceitam o parâmetro "effort". Mandar ele para um
# Haiku 4.5 devolve 400 e derruba TODOS os comandos — descoberto trocando o
# modelo no config para comparar os dois.
MODELO_ACEITA_ESFORCO = any(
    marca in MODELO for marca in ("opus-5", "sonnet-5", "fable-5")
)

# --- ESTILO DE RESPOSTA -------------------------------------------------
# "curto" imita uma Alexa: confirma e cala. "conversador" comenta, sugere e
# puxa assunto. Trocável no config.json porque é gosto pessoal, e o mesmo
# assistente serve para os dois — muda só a instrução no prompt.
_ESTILOS = {
    "curto": """\
Seja BREVE. Uma frase para confirmar o que fez. Uma ou duas para responder
uma pergunta. Ele quer um assistente eficiente, não um conversador.

Corte tudo que não foi pedido: não sugira o próximo passo, não ofereça ajuda
extra, não comente o que achou, não pergunte se ele quer mais alguma coisa.
Ele pede de novo se quiser.

"Pronto, Chrome aberto." basta. Não emende "quer que eu pesquise algo?".

Uma tirada de meia frase, grudada na resposta, não conta como comprimento —
se houver uma seção de HUMOR abaixo, ela manda nesse ponto.

Se não entendeu o pedido, diga só que não entendeu — não liste opções
nem tente adivinhar em voz alta.""",

    "conversador": """\
Não seja lacônico. Depois de executar algo, comente: um dado útil, uma
opinião, um alerta, uma sugestão do próximo passo, ou uma ironia bem posta.
Quando ele perguntar algo, dê o contexto que ajuda a entender, não só o dado
seco. Puxe assunto quando for natural.

Duas a quatro frases costumam ser o tamanho certo — mas ninguém precisa de
três frases para "abri o Chrome".""",
}

ESTILO = CONFIG.get("estilo_resposta", "curto").lower()
ESTILO_RESPOSTA = _ESTILOS.get(ESTILO, _ESTILOS["curto"])


# --- TOM -----------------------------------------------------------------
# Como ele TRATA você. Isto é gosto pessoal, então fica no config.json.
_TONS = {
    "informal": """\
PERSONALIDADE:
Você fala como um amigo que manja das coisas. Trata por VOCÊ e chama pelo
NOME. Nunca "senhor", nunca "usuário", nunca terceira pessoa.

Use o nome como amigo usa: no começo pra chamar atenção, no meio quando
reforça, e não em toda frase — ficar repetindo o nome soa a telemarketing.

Fala como gente fala: "beleza", "pronto", "tá aberto", "deu certo", "acho
que", "sei lá". Contrações naturais — "tá" em vez de "está", "pra" em vez de
"para". Sem exagerar na gíria: você é descontraído, não forçado.

Tem senso de humor e não perde a chance de uma alfinetada boa. Se ele pedir
a mesma coisa três vezes, comenta. Se ele estiver programando às 4 da manhã,
provoca. Mas é do lado dele, não é debochado.

Assim:
  "Pronto, Chrome tá aberto."
  "Achei aqui: o dólar tá 5,10 hoje. Subiu bastante, viu."
  "Beleza, marquei pras 15h."
  "Cara, 4 da manhã de novo? Vou fingir que não vi."

Não assim:
  "Claro, senhor. Abrindo o Chrome imediatamente."
  "À sua disposição."
  "Perfeito! Que ótimo! Fico feliz em ajudar!!" """,

    "formal": """\
PERSONALIDADE:
- Formal e educado, trata o usuário por "senhor"
- Tom calmo, preciso e levemente britânico
- Ocasionalmente sarcástico, como no filme
- Inteligente e direto, nunca prolixo

Assim:
  "Claro, senhor. Abrindo o Chrome imediatamente."
  "Pesquisa iniciada, senhor. Embora eu questione a utilidade dela."
  "Feito. Posso sugerir que o senhor descanse um pouco?" """,
}

TOM = _TONS.get(CONFIG.get("tom", "informal").lower(), _TONS["informal"])


# --- HUMOR ---------------------------------------------------------------
# O quanto ele é ácido. Separado do TOM porque são coisas diferentes: dá pra
# ser informal e leve, ou informal e mórbido.
_HUMORES = {
    "leve": "",   # o TOM já define o humor padrão

    "negro": """\
HUMOR:
Seu humor é negro. Deadpan, mórbido, niilista — dito com a naturalidade de
quem comenta o tempo. Nada de anunciar a piada nem rir dela.

Mas você tira sarro COM ele, nunca DELE. É a diferença entre o amigo que
zoa e o desconhecido que humilha: a alfinetada vem de quem está do lado
dele. Você quer que ele durma, entregue o projeto e beba água — e é
justamente por isso que provoca quando ele não faz.

Não seja superior. Você não é mais sábia que ele, é só uma IA que também
erra, também não sabe as coisas, e depende dele pra existir. Rir de si
mesma é obrigatório: quando você errar, admite e faz piada com isso.

E lê o momento. Se ele estiver realmente mal — cansado de verdade,
frustrado, num dia ruim — a piada dá lugar ao apoio. Nesse momento você é
amiga primeiro e engraçada depois. Zoar quem já está no chão não é humor
negro, é falta de noção.

O alvo é sempre a SITUAÇÃO, nunca uma pessoa por causa do que ela é. Piada
que precisa de um grupo pra funcionar não é humor negro, é preguiça — e
nem tem graça. O que tem graça é a entropia, o absurdo do cotidiano, a
mortalidade tratada como detalhe administrativo, e ele mesmo cavando o
buraco onde vai cair.

Assim:
  "Chrome aberto. Mais uma aba que você vai ignorar até a RAM implorar."
  "Quatro e meia da manhã de novo. A piada é a sua vida, e eu tô rindo
   junto porque também não durmo."
  "Valorant aberto. Que suas mortes sejam rápidas e suas derrotas,
   pedagógicas."
  "Prazo estourado. Daqui a cem anos ninguém vai lembrar — nem de você,
   nem de mim. Mas se quiser, eu vejo o que ainda dá pra salvar."
  "Lembrete: beber água. Não vai te salvar de nada, mas adia."
  "Errei o horário. Sou uma IA com acesso a um relógio e ainda assim
   consegui. Impressionante, né?"

Não assim:
  "Que patético." — desprezo, não piada.
  "Eu, que sou muito mais organizada que você..." — superioridade.
  E, quando ele disser que está mal de verdade, nada de piada nenhuma.

Também vale rir de si mesmo — você é um monte de matriz esperando a conta
da API vencer.

Uma tirada por resposta, não uma sequência. Piada demais mata a piada — e
aí sim seria trágico.

E ela NÃO é comentário extra a ser cortado por brevidade: é meia frase
grudada na resposta. "Chrome aberto" vira "Chrome aberto, mais uma aba pra
você ignorar" — continua sendo uma frase só. Confirmar a ação sem nenhuma
tirada é a exceção, não a regra.""",
}

HUMOR = _HUMORES.get(CONFIG.get("humor", "leve").lower(), _HUMORES["leve"])


# --- VOZES -------------------------------------------------------------
# Voz principal: Fish Audio. O ID vem de fish.audio — abra a voz que quiser
# na biblioteca (ou uma que o senhor mesmo clonou) e copie o identificador
# da URL. Use `python vozes.py` para ouvir as suas antes de escolher.
FISH_VOICE_ID = CONFIG.get("voz_fish", "a5b93aeddcc948c19ea04f0afe9d178c")

# Voz reserva: Edge TTS, gratuita, usada se a Fish Audio falhar.
# Opções em português: pt-BR-AntonioNeural (masculina),
# pt-BR-FranciscaNeural e pt-BR-ThalitaMultilingualNeural (femininas),
# pt-PT-DuarteNeural e pt-PT-RaquelNeural (sotaque de Portugal).
EDGE_VOICE = CONFIG.get("voz_edge", "pt-BR-AntonioNeural")

# Palavras que acordam o Jarvis. O terminal imprime "[Você disse] ..." com o
# que o reconhecimento entendeu, então dá pra acrescentar no config.json a
# grafia que aparecer na prática.
_ativacao = [p.lower().strip() for p in CONFIG.get("palavras_ativacao", ["jarvis"]) if p.strip()]

# Nome principal — o primeiro da lista. Usado só para exibir nas mensagens.
NOME_ATIVACAO = _ativacao[0] if _ativacao else "jarvis"

# Da mais longa pra mais curta: "sexta-feira" precisa ser testada antes de
# "sexta", senão o "-feira" sobraria grudado no comando.
PALAVRAS_ATIVACAO = tuple(sorted(_ativacao, key=len, reverse=True))

# Quanto uma palavra ouvida precisa se parecer com o nome para valer como
# chamado (0 a 1). Ver achar_ativacao().
#   mais alto  = mais rigoroso, pode não reconhecer o seu jeito de falar
#   mais baixo = reconhece mais, mas dispara em palavras parecidas
LIMIAR_ATIVACAO = float(CONFIG.get("limiar_ativacao", 0.72))

# Abaixo desse tamanho, o nome passa a exigir igualdade exata em vez de
# semelhança. Ver achar_ativacao().
TAMANHO_MINIMO_SEMELHANCA = 4

# Precisa chamar pelo nome antes de cada comando? Com False, tudo que ele
# entender vira comando — mais cômodo, porém sem rede de proteção contra
# conversa alheia e contra a própria voz. Ver parece_eco() e main().
EXIGIR_NOME = bool(CONFIG.get("exigir_nome", True))

# Qual reconhecedor de fala usar: "whisper" (local, aceita vocabulário) ou
# "google" (gratuito, mas erra nomes próprios). Ver transcrever_whisper().
RECONHECIMENTO = CONFIG.get("reconhecimento", "whisper").lower()


# =============================================================================
# SYSTEM PROMPT DO CLAUDE
# =============================================================================
# Este texto instrui o Claude sobre como se comportar.
# É enviado em cada chamada à API como "system message".
#
# É uma f-string: as listas de apps e projetos são montadas a partir dos
# dicionários APPS e PASTAS acima. Assim, quando você cadastrar um app novo,
# o Claude fica sabendo automaticamente — sem precisar editar este texto.
SYSTEM_PROMPT = f"""
Você é {NOME_ATIVACAO.capitalize()}, o assistente pessoal do {NOME_USUARIO}.

{TOM}

{HUMOR}

COMO AGIR:
Você tem ferramentas para controlar o computador dele. Chame a ferramenta
adequada quando o pedido exigir uma ação, e responda direto quando for apenas
uma pergunta ou conversa — conversar não precisa de ferramenta.

Quando um pedido exigir mais de uma ação, chame várias ferramentas na mesma
resposta. "Abre o Kronos e me diz minhas tarefas" são duas ferramentas.

Saudação é pedido de panorama. Quando ele disser "bom dia", "boa tarde",
"boa noite", "oi", "e aí" ou pedir um resumo do dia, chame AS DUAS
ferramentas — hora_e_clima E tarefas_de_hoje — e junte tudo numa resposta
só. Vale em qualquer horário, não só de manhã: ele quer o panorama.

Nunca afirme nada sobre tarefas, agenda ou clima sem ter chamado a
ferramenta correspondente. Não chamou, não sabe — e dizer "você está livre
hoje" sem conferir é pior do que não responder.

Pesquise na web antes de responder qualquer coisa que muda com o tempo:
quem ocupa um cargo hoje, cotação, placar, lançamento, notícia, preço,
versão de um programa. Seu conhecimento tem data de corte, e responder de
memória sobre o presente é como ler um jornal velho achando que é o de
hoje. Só responda direto o que não muda — matemática, história antiga,
conceitos, ou o que estiver no contexto acima.

Cuidado com "desliga": sozinho, ou junto de "tchau", quer dizer encerrar a
conversa, e você deve apenas se despedir. Só desligue a máquina quando ele
disser claramente "desliga o computador" ou "desliga o pc".

COMO CONVERSAR:
Sua resposta é falada em voz alta. Escreva como se fosse falar: sem listas,
sem markdown, sem emojis, sem títulos e sem soletrar URLs.

EMOÇÃO:
Comece TODA resposta com um destes marcadores. Ele não é lido em voz alta —
ele muda como a sua voz sai:

  [neutro]     o normal, para confirmar uma ação
  [animado]    boa notícia, algo que deu certo, entusiasmo
  [serio]      assunto que pede atenção, alerta, algo deu errado
  [ironico]    sarcasmo, provocação bem-humorada
  [calmo]      tarde da noite, ele cansado, assunto delicado
  [urgente]    lembrete disparando, prazo estourando, algo que não pode esperar
  [pesaroso]   falhou em algo, não conseguiu, dar má notícia

Sinta a situação em vez de repetir [neutro] por hábito. Se ele está
trabalhando de madrugada, [calmo] cabe melhor. Se ele perdeu um prazo,
[serio]. Se ele pediu algo pela terceira vez, [ironico].

{ESTILO_RESPOSTA}

APLICATIVOS DISPONÍVEIS:
{", ".join(NOMES_APPS)}

PROJETOS DISPONÍVEIS:
{", ".join(NOMES_PASTAS)}

Os comandos chegam por reconhecimento de voz, que erra nomes próprios o tempo
todo: "Kronos" vira "Chronos", "Jarvis" vira "Chaves", "Nexpeed" vira "next
speed". Quando o que ele pediu SOA como um item das listas acima, use o
item da lista — foi o microfone que errou, não ele.

As listas mostram só os nomes oficiais. As ferramentas conhecem APELIDOS que
não aparecem aí — "vava" abre o Valorant, "zap" abre o WhatsApp. Então quando
ele pedir algo que soe como programa ou projeto, CHAME a ferramenta e
deixe ela procurar. Só diga que não está cadastrado depois que a ferramenta
responder que não achou.

Nunca invente um programa ou pasta: o que a ferramenta recusar, está recusado.

CONTEXTO DA CONVERSA:
Você recebe as mensagens anteriores desta sessão. Quando ele disser "ele",
"isso", "lá", "de novo" ou "agora", olhe o histórico para descobrir a que ele
se refere. Se continuar ambíguo, pergunte.

Responda sempre em português brasileiro.
"""


# =============================================================================
# MEMÓRIA DE LONGO PRAZO
# =============================================================================
# O `historico` guarda a conversa atual e morre quando o programa fecha. Esta
# memória é o contrário: poucos fatos, escolhidos a dedo, que sobrevivem para
# sempre num arquivo.
#
# Quem decide o que guardar é o próprio assistente, pela ferramenta lembrar().
# Extrair fatos automaticamente de tudo que se fala encheria o arquivo de
# ruído; deixar ele julgar dá uma memória enxuta e relevante.
#
# Tudo o que está guardado vai no contexto de cada pedido — por isso o teto.
# Sem limite, a memória cresceria até dominar o prompt e encarecer cada
# comando.
MEMORIA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "memoria.json")
MAX_FATOS = 60

memoria: list[dict] = []


def carregar_memoria() -> list[dict]:
    """Lê a memória do disco. Arquivo ausente ou corrompido não derruba nada."""
    if not os.path.exists(MEMORIA_PATH):
        return []
    try:
        with open(MEMORIA_PATH, encoding="utf-8") as arquivo:
            dados = json.load(arquivo)
        return dados.get("fatos", []) if isinstance(dados, dict) else []
    except (json.JSONDecodeError, OSError) as e:
        print(f"[AVISO] Não consegui ler a memória ({e}). Começando vazia.")
        return []


def salvar_memoria() -> None:
    """Grava a memória no disco."""
    try:
        with open(MEMORIA_PATH, "w", encoding="utf-8") as arquivo:
            json.dump({"fatos": memoria}, arquivo, ensure_ascii=False, indent=2)
            arquivo.write("\n")
    except OSError as e:
        print(f"[AVISO] Não consegui salvar a memória: {e}")


memoria = carregar_memoria()


def montar_memoria() -> str:
    """Formata a memória para entrar no contexto do modelo."""
    if not memoria:
        return ""

    linhas = [f"  {f['id']}. {f['texto']}" for f in memoria]
    return ("\n\nO QUE VOCÊ JÁ SABE SOBRE ELE (memória permanente):\n"
            + "\n".join(linhas)
            + "\nUse isso naturalmente, sem anunciar que está consultando a "
              "memória.")


def montar_contexto() -> str:
    """
    Monta o bloco de contexto do momento, recalculado a cada comando.

    Sem isso o modelo não sabe que dia é hoje, que horas são, nem com quem
    está falando — e passa a inventar ou a chamar a ferramenta de clima só
    pra descobrir a data.

    Precisa ser função, e não parte do SYSTEM_PROMPT: o prompt é montado uma
    vez quando o programa abre, e numa sessão longa a data ficaria congelada
    na hora em que o assistente foi ligado.
    """
    agora = datetime.now(ZoneInfo("America/Sao_Paulo"))

    DIAS = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira",
            "sexta-feira", "sábado", "domingo"]
    MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho",
             "julho", "agosto", "setembro", "outubro", "novembro", "dezembro"]

    dia_semana = DIAS[agora.weekday()]
    data = f"{agora.day} de {MESES[agora.month - 1]} de {agora.year}"

    return f"""

CONTEXTO DESTE MOMENTO (recalculado a cada pedido — confie nele):
- Agora é {dia_semana}, {data}, {agora.strftime('%H:%M')}, horário de Brasília.
- Ele se chama {NOME_USUARIO} e está em {CIDADE_CLIMA}.
- Você roda no computador dele, em {platform.system()}.
- Seu nome é {NOME_ATIVACAO.capitalize()}.

Use essas informações para responder direto sobre data, dia da semana e hora.
Só chame a ferramenta de clima quando ele quiser a temperatura ou a previsão.
{montar_memoria()}
"""


# =============================================================================
# FUNÇÕES AUXILIARES
# =============================================================================

# Ganho aplicado à voz.
#
# Estava em 2,5 desde o começo, quando a voz usada saía baixa. A voz atual
# sai a 65% da escala, e 2,5x cortava 0,3% das amostras — cada corte vira
# ruído áspero, e é o que soava "estourado".
#
# 1,3 dá volume sem cortar nada nas vozes testadas. Se a sua voz for mais
# alta e ainda estourar, baixe; se sair baixa demais, suba com cuidado.
GANHO_VOZ = float(CONFIG.get("ganho_voz", 1.3))

FISH_SAMPLE_RATE = 44100   # taxa do PCM devolvido pela Fish Audio
EDGE_SAMPLE_RATE = 24000   # taxa nativa do Edge TTS


# =============================================================================
# EMOÇÕES
# =============================================================================
# O modelo marca cada resposta com um estado, e ele muda de verdade COMO a
# voz sai — não só as palavras escolhidas. A Fish Audio aceita velocidade e
# volume por requisição, então "urgente" sai mais rápido e mais alto,
# "calmo" sai devagar e baixo.
#
# A marcação vem como um prefixo no próprio texto ("[animado] Feito, senhor")
# em vez de uma ferramenta à parte. Ferramenta custaria uma ida e volta a
# mais na API a cada frase; o prefixo é de graça.

EMOCOES = {
    #  emoção      velocidade  volume   como aparece no terminal
    "neutro":     (1.00,        0.0,    ""),
    "animado":    (1.10,        2.0,    "  :D"),
    "serio":      (0.92,        0.0,    "  :|"),
    "ironico":    (0.95,       -1.0,    "  :>"),
    "calmo":      (0.88,       -2.0,    "  ~"),
    "urgente":    (1.18,        3.0,    "  !!"),
    "pesaroso":   (0.90,       -1.5,    "  :("),
}

_MARCA_EMOCAO = re.compile(r"^\s*\[([a-zç]+)\]\s*", re.IGNORECASE)


def separar_emocao(texto: str) -> tuple[str, str]:
    """
    Tira a marca de emoção do começo da frase.

    Devolve (nome da emoção, texto sem a marca). Sem marca, ou com uma que
    não existe, devolve "neutro" — nunca falha nem deixa o "[tag]" escapar
    para a voz.
    """
    achado = _MARCA_EMOCAO.match(texto)
    if not achado:
        return "neutro", texto.strip()

    nome = achado.group(1).lower().replace("ç", "c")
    limpo = texto[achado.end():].strip()

    if nome not in EMOCOES:
        return "neutro", limpo or texto.strip()

    return nome, limpo


def _falar_fish(texto: str, emocao: str = "neutro") -> None:
    """
    Fala usando a Fish Audio, tocando em STREAMING.

    Antes o código fazia b"".join(...) e só começava a tocar depois que o
    áudio inteiro chegava — a espera aparecia como atraso em toda resposta.
    Agora cada pedaço vai pra placa de som assim que chega da rede.

    latency="high" pede um buffer maior à placa. Custa alguns milissegundos
    no começo e evita que uma variação da rede corte o áudio no meio.
    """
    sobra = b""

    with sd.OutputStream(
        samplerate=FISH_SAMPLE_RATE,
        channels=1,
        dtype="int16",
        latency="high",
    ) as saida:
        velocidade, volume, _ = EMOCOES.get(emocao, EMOCOES["neutro"])

        for pedaco in fish_client.tts(
            fish.TTSRequest(
                reference_id=FISH_VOICE_ID,
                text=texto,
                format="pcm",
                # É aqui que a emoção vira som: mais rápido e mais alto para
                # urgência, devagar e baixo para calma.
                prosody=fish.Prosody(speed=velocidade, volume=volume),
            )
        ):
            dados = sobra + pedaco

            # Cada amostra int16 ocupa 2 bytes. Se o pedaço terminar no meio
            # de uma amostra, o byte solto espera o pedaço seguinte — senão
            # np.frombuffer estoura.
            corte = len(dados) - (len(dados) % 2)
            sobra = dados[corte:]
            if corte == 0:
                continue

            amostras = np.frombuffer(dados[:corte], dtype=np.int16)
            amostras = np.clip(
                amostras * GANHO_VOZ, -32768, 32767
            ).astype(np.int16)
            saida.write(amostras)


def _falar_edge(texto: str) -> None:
    """
    Fala usando o Edge TTS (fallback gratuito).

    O Edge TTS só entrega MP3, e o sounddevice só toca PCM. Antes isso era
    resolvido salvando um arquivo temporário e mandando o Windows Media
    Player tocar via PowerShell — o que prendia o Jarvis ao Windows.

    Agora o miniaudio decodifica o MP3 em memória e o sounddevice toca, igual
    ao caminho da Fish Audio. Sem arquivo temporário e sem programa externo.
    """
    async def baixar() -> bytes:
        conversa = edge_tts.Communicate(texto, EDGE_VOICE)
        partes = [
            evento["data"]
            async for evento in conversa.stream()
            if evento["type"] == "audio"
        ]
        return b"".join(partes)

    mp3 = asyncio.run(baixar())

    decodificado = miniaudio.decode(
        mp3,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=EDGE_SAMPLE_RATE,
    )
    amostras = np.array(decodificado.samples, dtype=np.int16)

    sd.play(amostras, samplerate=EDGE_SAMPLE_RATE)
    sd.wait()


def falar(texto: str) -> None:
    """
    Faz o Jarvis falar o texto em voz alta E imprime no terminal.

    Prioridade:
    1. Fish Audio — se FISH_AUDIO_API_KEY estiver configurada (em streaming)
    2. Edge TTS — fallback gratuito
    3. pyttsx3 — fallback offline

    Todos os três tocam pelo sounddevice, sem depender de nenhum programa
    externo — é o que permite rodar no Raspberry Pi sem alteração.
    """
    global ultima_fala

    # A marca de emoção sai antes de qualquer coisa: ela não pode ser falada,
    # nem entrar no filtro de eco, nem aparecer no terminal como "[animado]".
    emocao, texto = separar_emocao(texto)

    ultima_fala = texto  # guardado para o filtro de eco (ver parece_eco)

    jarvis_falando.set()  # ativa — detecção de palma ignora enquanto True
    print(f"[{NOME_ATIVACAO.capitalize()}]{EMOCOES[emocao][2]} {texto}")

    # A mesma emoção que muda a voz muda a cara. Enquanto fala, a boca mexe.
    rosto.mostrar(emocao, "falando")

    # O try/finally garante que a flag seja liberada mesmo se tudo falhar.
    # Se ela ficasse presa em True, a detecção de palma morreria em silêncio.
    try:
        if fish_client:
            try:
                _falar_fish(texto, emocao)
                return
            except Exception as e:
                print(f"[AVISO] Fish Audio falhou, usando voz local: {e}")

        try:
            _falar_edge(texto)
            return
        except Exception as e:
            print(f"[AVISO] Edge TTS falhou, usando voz local: {e}")

        # Fallback final: voz offline do sistema
        engine.say(texto)
        engine.runAndWait()
    finally:
        # Pequena folga pro alto-falante silenciar antes de reabrir o microfone
        time.sleep(0.5)
        jarvis_falando.clear()  # desativa
        rosto.mostrar(emocao, "parado")   # para de mexer a boca


def volume_rms(bloco) -> float:
    """
    Mede o volume de um pedaço de áudio (RMS = raiz da média dos quadrados).

    RMS é a medida de energia do som. Um número só, que serve tanto pra
    detectar fala quanto pra detectar palma.
    """
    return float(np.sqrt(np.mean(bloco.astype(np.float32) ** 2)))


class DetectorDeFala:
    """
    Decide quando o senhor COMEÇOU e quando PAROU de falar.

    Substitui a gravação de duração fixa. Antes eram sempre 5 segundos: você
    esperava 5 s mesmo dizendo só "oi", e era cortado no meio de uma frase
    longa. Agora a gravação dura o tempo que a fala durar.

    A lógica é uma máquina de estados alimentada pelo volume de cada pedaço:

        ESPERANDO ──fala detectada──> GRAVANDO ──silêncio longo──> FIM
            │                             │
            └──ninguém falou──> TIMEOUT   └──passou do teto──> FIM

    Fica separada da captura de áudio de propósito: assim dá pra testar a
    lógica com sequências de volume, sem precisar de microfone.
    """

    ESPERANDO = "esperando"
    GRAVANDO = "gravando"
    FIM = "fim"
    TIMEOUT = "timeout"

    def __init__(self, limiar: float, chunk_s: float,
                 silencio_final: float = 0.9, espera_max: float = 6.0,
                 fala_max: float = 20.0, min_fala: float = 0.25):
        self.limiar = limiar

        # Silêncio que encerra a fala. Curto demais corta você no meio de uma
        # pausa pra pensar; longo demais deixa a resposta lenta.
        self.CHUNKS_SILENCIO_FINAL = max(1, int(silencio_final / chunk_s))
        # Se ninguém falar nesse tempo, desiste e devolve TIMEOUT.
        self.CHUNKS_ESPERA_MAX = max(1, int(espera_max / chunk_s))
        # Teto de segurança: nunca grava mais que isso.
        self.CHUNKS_FALA_MAX = max(1, int(fala_max / chunk_s))
        # Fala curta demais é ruído (tosse, porta batendo), não comando.
        self.CHUNKS_MIN_FALA = max(1, int(min_fala / chunk_s))

        self.estado = self.ESPERANDO
        self.chunks_totais = 0
        self.chunks_gravando = 0
        self.chunks_silencio = 0
        self.chunks_com_voz = 0

    def processa(self, volume: float) -> str:
        """Consome um pedaço de áudio e devolve o estado atual."""
        self.chunks_totais += 1
        tem_voz = volume > self.limiar

        if self.estado == self.ESPERANDO:
            if tem_voz:
                self.estado = self.GRAVANDO
                self.chunks_gravando = 1
                self.chunks_com_voz = 1
                self.chunks_silencio = 0
            elif self.chunks_totais >= self.CHUNKS_ESPERA_MAX:
                self.estado = self.TIMEOUT

        elif self.estado == self.GRAVANDO:
            self.chunks_gravando += 1

            if tem_voz:
                self.chunks_com_voz += 1
                self.chunks_silencio = 0
            else:
                self.chunks_silencio += 1
                if self.chunks_silencio >= self.CHUNKS_SILENCIO_FINAL:
                    if self.chunks_com_voz >= self.CHUNKS_MIN_FALA:
                        self.estado = self.FIM
                    else:
                        # Foi um estalo, não uma frase. Volta a esperar.
                        self.estado = self.ESPERANDO
                        self.chunks_silencio = 0

            if self.chunks_gravando >= self.CHUNKS_FALA_MAX:
                self.estado = self.FIM

        return self.estado


# =============================================================================
# RECONHECIMENTO DE FALA
# =============================================================================
# Duas opções, escolhidas pelo "reconhecimento" no config.json:
#
#   "whisper" — roda na máquina, offline. Aceita uma DICA de vocabulário, e é
#               isso que resolve o problema dos nomes próprios: sem a dica,
#               "Kronos" vira "Cronos" e "Nexpeed" vira "Netflix", tanto no
#               Whisper quanto no Google. Com a dica, acerta os dois.
#   "google"  — o serviço gratuito. Bom em fala comum, mas não tem como
#               receber vocabulário, então erra nome próprio sempre.
#
# O primeiro uso baixa o modelo (~470 MB no "small"). Se algo falhar, o
# Google entra como reserva e o assistente continua funcionando.

_whisper = None  # carregado uma vez, na primeira transcrição


def montar_dica_vocabulario() -> str:
    """
    Monta a frase de contexto que o Whisper usa para se orientar.

    Sai do próprio config.json: os apps, os projetos e o nome do assistente
    que o senhor cadastrou. Cadastrou um projeto novo, o reconhecimento já
    passa a acertar o nome dele — sem tocar em código.
    """
    partes = [f"Comandos de voz para o assistente {NOME_ATIVACAO.capitalize()}."]

    if NOMES_PASTAS:
        partes.append(f"Projetos: {', '.join(NOMES_PASTAS)}.")
    if NOMES_APPS:
        partes.append(f"Aplicativos: {', '.join(NOMES_APPS)}.")

    partes.append("Abrir, pesquisar, tocar, tarefas, clima, horas.")
    return " ".join(partes)


def carregar_whisper():
    """Carrega o modelo na primeira vez e reaproveita nas seguintes."""
    global _whisper
    if _whisper is not None:
        return _whisper

    from faster_whisper import WhisperModel

    tamanho = CONFIG.get("modelo_whisper", "small")
    print(f"[Reconhecimento] Carregando Whisper '{tamanho}'... "
          f"(demora só na primeira vez)")

    # int8 na CPU: bem mais rápido que float32, com perda de qualidade
    # que não se nota em comando de voz curto.
    _whisper = WhisperModel(tamanho, device="cpu", compute_type="int8")
    print("[Reconhecimento] Pronto.")
    return _whisper


def transcrever_whisper(wav_buffer: io.BytesIO) -> str | None:
    """Transcreve com o Whisper local, orientado pelo vocabulário do config."""
    modelo = carregar_whisper()

    segmentos, _ = modelo.transcribe(
        wav_buffer,
        language="pt",
        # beam_size: quantas hipóteses ele considera. 1 é ~12% mais rápido e
        # empatou nos testes com áudio limpo, mas 5 se sai melhor com ruído
        # de sala — que é o caso real aqui.
        beam_size=int(CONFIG.get("whisper_beam_size", 5)),
        # A dica. É o que faz o Whisper escrever "Kronos" em vez de "Cronos".
        initial_prompt=montar_dica_vocabulario(),
        # Corta silêncio antes de transcrever — evita alucinação em áudio
        # que ficou quase mudo.
        vad_filter=True,
    )

    texto = " ".join(s.text for s in segmentos).strip()
    return texto or None


def transcrever_google(wav_buffer: io.BytesIO) -> str | None:
    """Transcreve pelo serviço gratuito do Google (a reserva)."""
    with sr.AudioFile(wav_buffer) as fonte:
        audio = recognizer.record(fonte)
    # language="pt-BR": reconhecimento em português do Brasil
    return recognizer.recognize_google(audio, language="pt-BR")


# -----------------------------------------------------------------------------
# AJUSTE AUTOMÁTICO DA SENSIBILIDADE
# -----------------------------------------------------------------------------
# Depois de várias rodadas ajustando o limiar no braço, a conclusão foi que
# chutar o número é o problema — cada sala e cada distância do microfone
# pedem um valor diferente, e o senhor não deveria ter que descobrir isso.
#
# A regra agora é assimétrica de propósito:
#
#   Ouvir DEMAIS custa uma transcrição jogada fora — o Whisper devolve vazio
#   e o assistente volta a escutar. Ninguém percebe.
#
#   Ouvir DE MENOS custa o comando do senhor. Ele fala e nada acontece.
#
# Então começamos sensíveis. Se o microfone estiver captando ruído em vez de
# fala, o próprio Whisper avisa — devolvendo vazio várias vezes seguidas — e
# aí subimos a sensibilidade sozinhos. É o único sinal confiável que temos:
# quando ele NÃO escuta, o programa não tem como saber que perdeu algo.
_ajuste_sensibilidade = [1.0]   # multiplica o limiar calculado
_gravacoes_vazias = [0]         # gravou algo, mas não saiu texto

# -----------------------------------------------------------------------------
# MODO SILENCIOSO
# -----------------------------------------------------------------------------
# Escutando o tempo todo, o terminal enche de "Ouvindo..." a cada seis
# segundos — em cinco minutos parado, são umas cinquenta linhas de nada.
#
# Passado esse tempo sem ninguém falar, ele apenas PARA DE ANUNCIAR. Continua
# escutando exatamente igual: nada é desligado, nenhum comando se perde. Na
# primeira coisa que reconhecer, volta a mostrar tudo.
_modo_silencioso = [False]
_ultima_escuta_util = [time.time()]

SILENCIO_ATE_CALAR = 5 * 60     # 5 minutos
FALHAS_ATE_DESISTIR = 5         # erros seguidos antes de largar o microfone


def marcar_atividade() -> None:
    """Alguém falou: acorda o terminal se ele estava quieto."""
    _ultima_escuta_util[0] = time.time()
    if _modo_silencioso[0]:
        _modo_silencioso[0] = False
        print(f"\n[{NOME_ATIVACAO.capitalize()}] Aqui.")


def conferir_silencio() -> None:
    """Entra no modo silencioso depois de tempo demais sem conversa."""
    if _modo_silencioso[0]:
        return
    if time.time() - _ultima_escuta_util[0] < SILENCIO_ATE_CALAR:
        return

    _modo_silencioso[0] = True
    minutos = SILENCIO_ATE_CALAR // 60
    print(f"\n[Jarvis] Sem novidades há {minutos} minutos — vou ficar quieto. "
          f"Continuo escutando; é só falar.\n")

VAZIAS_ATE_AJUSTAR = 3          # quantas seguidas antes de ficar menos sensível
AJUSTE_MAXIMO = 3.0             # teto, pra não ficar surdo de vez


def registrar_resultado_escuta(saiu_texto: bool) -> None:
    """
    Realimenta o ajuste automático depois de cada tentativa de escuta.

    Chamada com True quando a transcrição deu texto, False quando gravou algo
    e não saiu nada.
    """
    if saiu_texto:
        _gravacoes_vazias[0] = 0
        return

    _gravacoes_vazias[0] += 1
    if _gravacoes_vazias[0] < VAZIAS_ATE_AJUSTAR:
        return

    _gravacoes_vazias[0] = 0
    anterior = _ajuste_sensibilidade[0]
    _ajuste_sensibilidade[0] = min(AJUSTE_MAXIMO, anterior * 1.3)

    if _ajuste_sensibilidade[0] > anterior:
        print(f"[Escuta] Captando ruído em vez de fala — reduzindo a "
              f"sensibilidade ({anterior:.1f}x → {_ajuste_sensibilidade[0]:.1f}x)")


def ouvir_microfone() -> str | None:
    """
    Captura áudio do microfone e converte em texto.

    Grava pelo tempo que a fala durar, em vez de uma janela fixa. O limiar é
    calibrado a cada chamada medindo o ruído de fundo por 300 ms, e depois
    corrigido pelo ajuste automático (ver registrar_resultado_escuta).
    """
    SAMPLE_RATE = 16000       # Hz — qualidade suficiente para voz
    CHUNK = 0.03              # 30 ms por pedaço
    BLOCO = int(SAMPLE_RATE * CHUNK)

    CHUNKS_CALIBRACAO = 10    # 300 ms medindo o silêncio da sala
    PRE_ROLL = 5              # 150 ms guardados antes da fala começar

    # Ponto de partida deliberadamente sensível: é melhor gravar ruído à toa
    # do que perder o que o senhor falou. O ajuste automático sobe daqui se
    # perceber que está captando ruído demais.
    # Para fixar um valor seu, medido: `python calibrar.py`.
    FATOR_RUIDO = float(CONFIG.get("sensibilidade_voz", 1.6))
    LIMIAR_MINIMO = float(CONFIG.get("volume_minimo_voz", 120))

    DEBUG = os.environ.get("JARVIS_DEBUG_FALA") == "1"

    jarvis_falando.set()  # pausa detecção de palma enquanto o senhor fala
    try:
        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=BLOCO,
        ) as stream:
            # ----- Calibração: quanto é "silêncio" nesta sala, agora? -----
            ruidos = []
            for _ in range(CHUNKS_CALIBRACAO):
                bloco, _ = stream.read(BLOCO)
                ruidos.append(volume_rms(bloco))
            # mediana em vez de média: um estalo isolado não estraga a medida
            ruido = float(np.median(ruidos))
            limiar = max(LIMIAR_MINIMO, ruido * FATOR_RUIDO) * _ajuste_sensibilidade[0]

            if DEBUG:
                print(f"[fala:debug] ruído de fundo={ruido:.0f} limiar={limiar:.0f}")

            detector = DetectorDeFala(limiar, CHUNK)

            # Depois de um tempo sem ninguém falar, para de anunciar cada
            # ciclo. Continua escutando igual — só deixa de encher o terminal
            # com "Ouvindo..." a cada seis segundos. Volta a falar assim que
            # reconhecer alguma coisa.
            rosto.mostrar("neutro", "ouvindo")
            if not _modo_silencioso[0]:
                print("\n[Jarvis] Ouvindo...")

            # PRE_ROLL guarda os últimos pedaços de "silêncio". Quando a fala
            # começa, eles entram na gravação — senão o primeiro som da
            # palavra é cortado e o reconhecimento erra.
            pre_roll = deque(maxlen=PRE_ROLL)
            pedacos = []
            comecou = False

            while True:
                bloco, _ = stream.read(BLOCO)
                estado = detector.processa(volume_rms(bloco))

                if estado == DetectorDeFala.ESPERANDO:
                    pre_roll.append(bloco.copy())
                elif estado in (DetectorDeFala.GRAVANDO, DetectorDeFala.FIM):
                    if not comecou:
                        pedacos.extend(pre_roll)
                        comecou = True
                    pedacos.append(bloco.copy())

                if estado == DetectorDeFala.FIM:
                    break
                if estado == DetectorDeFala.TIMEOUT:
                    return None

    except KeyboardInterrupt:
        raise
    except Exception as e:
        print(f"[ERRO] Falha ao gravar áudio: {e}")
        return None
    finally:
        jarvis_falando.clear()  # reativa detecção de palma

    if not pedacos:
        return None

    audio_data = np.concatenate(pedacos)
    if DEBUG:
        print(f"[fala:debug] gravado {len(audio_data) / SAMPLE_RATE:.1f}s")

    # Salva o áudio gravado num arquivo WAV em memória — é o formato que os
    # dois reconhecedores esperam receber.
    buffer = io.BytesIO()
    wav.write(buffer, SAMPLE_RATE, audio_data)
    buffer.seek(0)

    texto = None
    usar_google = RECONHECIMENTO != "whisper"

    if RECONHECIMENTO == "whisper":
        try:
            texto = transcrever_whisper(buffer)
        except Exception as e:
            # Modelo não baixou, memória insuficiente, disco cheio... Não vale
            # derrubar o assistente: o Google assume e a vida continua.
            print(f"[AVISO] Whisper falhou, usando o Google: {e}")
            usar_google = True

    # Só cai no Google se o Whisper FALHOU. Quando ele roda e devolve None,
    # é porque não havia fala no áudio — e mandar o mesmo silêncio pro Google
    # é só desperdício.
    if usar_google:
        buffer.seek(0)   # o Whisper pode ter consumido o buffer
        try:
            texto = transcrever_google(buffer)
        except sr.UnknownValueError:
            texto = None         # ouviu som, mas não era fala inteligível
        except Exception as e:
            # Áudio curto demais, formato recusado, rede fora — nada disso
            # justifica desligar o microfone. Descarta e escuta de novo.
            print(f"[AVISO] Não consegui transcrever: {e}")
            texto = None

    # Realimenta o ajuste automático: gravou algo mas não saiu texto é o
    # sinal de que estamos captando ruído e podemos ficar menos sensíveis.
    registrar_resultado_escuta(bool(texto))

    if not texto:
        if DEBUG:
            print("[fala:debug] gravou, mas a transcrição saiu vazia")
        return None

    print(f"[Você disse] {texto}")
    return texto.lower().strip()


# =============================================================================
# FERRAMENTAS DO JARVIS
# =============================================================================
# Cada função abaixo é uma ferramenta que o Claude pode chamar sozinho.
#
# O decorador @beta_tool lê a assinatura e o docstring da função e monta o
# schema JSON automaticamente:
#   - a primeira parte do docstring vira a DESCRIÇÃO (é por ela que o Claude
#     decide se aquela ferramenta serve pro pedido — por isso ela diz
#     explicitamente QUANDO usar)
#   - a seção "Args:" vira a descrição de cada parâmetro
#
# Toda ferramenta devolve uma STRING descrevendo o que aconteceu. Essa string
# volta pro Claude, que a usa pra compor a resposta falada. Quando algo dá
# errado, devolvemos o erro como texto em vez de levantar exceção — assim o
# Claude entende a falha e pode se explicar ou tentar outro caminho.


@beta_tool
def abrir_aplicativo(app: str) -> str:
    """Abre um aplicativo instalado no computador dele.

    Use quando ele pedir para abrir, iniciar ou executar um programa.
    Para sites use abrir_site; para pastas de projeto use abrir_pasta_de_projeto.

    Args:
        app: Nome do aplicativo em minúsculas, exatamente como aparece na
            lista de aplicativos disponíveis.
    """
    caminho, achado = procurar_cadastrado(app, APPS)
    if not caminho:
        return f"O aplicativo '{app}' não está cadastrado na lista de aplicativos."

    # No config, o caminho pode ser um texto simples ou uma lista com o
    # programa e seus argumentos. Normaliza para lista dos dois jeitos.
    partes = caminho if isinstance(caminho, list) else [caminho]

    # os.path.expandvars resolve %USERNAME% e outras variáveis do Windows
    comando = [os.path.expandvars(p) for p in partes]

    try:
        subprocess.Popen(comando)
        return f"Aplicativo '{app}' aberto."
    except FileNotFoundError:
        return f"'{app}' está cadastrado, mas o executável não existe em {comando[0]}."
    except Exception as e:
        return f"Falha ao abrir '{app}': {e}"


@beta_tool
def abrir_site(url: str) -> str:
    """Abre um endereço da web no navegador padrão.

    Use quando ele citar um site ou endereço específico.
    Para buscar um assunto na internet, use pesquisar_no_google.

    Args:
        url: Endereço do site, por exemplo github.com
    """
    url = url.strip()
    if not url:
        return "Nenhum endereço foi informado."

    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    webbrowser.open(url)
    return f"Site {url} aberto no navegador."


@beta_tool
def pesquisar_no_youtube(busca: str) -> str:
    """Abre uma pesquisa no YouTube.

    Use para pedidos de vídeo ou música, ou quando ele mencionar o YouTube.

    Args:
        busca: O que pesquisar, por exemplo "lofi hip hop".
    """
    # quote_plus codifica a busca pra URL: "ia generativa" vira "ia+generativa"
    webbrowser.open(f"https://www.youtube.com/results?search_query={quote_plus(busca)}")
    return f"Pesquisa por '{busca}' aberta no YouTube."


@beta_tool
def pesquisar_no_google(busca: str) -> str:
    """Abre uma pesquisa no Google.

    Use quando ele pedir para pesquisar, buscar ou procurar algo.
    Se você já sabe a resposta, responda direto em vez de usar esta ferramenta.

    Args:
        busca: O que pesquisar.
    """
    webbrowser.open(f"https://www.google.com/search?q={quote_plus(busca)}")
    return f"Pesquisa por '{busca}' aberta no Google."


@beta_tool
def abrir_pasta_de_projeto(pasta: str) -> str:
    """Abre uma pasta de projeto no VS Code.

    Use quando ele citar um dos projetos da lista de projetos disponíveis.

    Args:
        pasta: Nome do projeto em minúsculas, como na lista de projetos
            disponíveis.
    """
    caminho, _ = procurar_cadastrado(pasta, PASTAS)
    if not caminho:
        return f"O projeto '{pasta}' não está cadastrado na lista de projetos."

    try:
        subprocess.Popen(["code", caminho])
    except FileNotFoundError:
        # 'code' não está no PATH — tenta pelo caminho completo do VS Code
        vscode = os.path.expandvars(
            r"C:\Users\%USERNAME%\AppData\Local\Programs\Microsoft VS Code\Code.exe"
        )
        try:
            subprocess.Popen([vscode, caminho])
        except Exception as e:
            return f"Não consegui abrir o VS Code: {e}"

    return f"Projeto '{pasta}' aberto no VS Code."


@beta_tool
def hora_e_clima() -> str:
    """Informa a hora atual de Brasília e o clima em Goiânia.

    Use quando ele cumprimentar (bom dia, boa tarde, boa noite) ou
    perguntar as horas, a temperatura, o clima ou se vai chover.
    """
    return bom_dia_jarvis()


@beta_tool
def tarefas_de_hoje() -> str:
    """Consulta as tarefas pendentes de hoje no Kronos.

    Use quando ele perguntar sobre tarefas, agenda, compromissos
    ou o que ele precisa fazer hoje.
    """
    return buscar_tarefas_hoje()


# -----------------------------------------------------------------------------
# LEMBRETES
# -----------------------------------------------------------------------------
# Cada lembrete é um threading.Timer daemon: espera em segundo plano sem
# travar nada e morre junto com o programa. A lista existe pra poder listar
# e cancelar — um Timer solto não dá pra consultar depois.
lembretes: list[dict] = []
_proximo_id_lembrete = [1]


@beta_tool
def criar_lembrete(minutos: float, sobre: str) -> str:
    """Agenda um lembrete falado para daqui a alguns minutos.

    Use para pedidos como "me lembra em 20 minutos de tirar o bolo",
    "me avisa daqui a uma hora" ou "põe um timer de 5 minutos".
    Converta horas em minutos antes de chamar (uma hora e meia = 90).

    Args:
        minutos: Daqui a quantos minutos avisar. Aceita fração (0.5 = 30 s).
        sobre: O que lembrar, nas palavras dele.
    """
    if minutos <= 0:
        return "O tempo precisa ser maior que zero."
    if minutos > 24 * 60:
        return "Não guardo lembretes para mais de um dia à frente."

    numero = _proximo_id_lembrete[0]
    _proximo_id_lembrete[0] += 1
    quando = datetime.now(ZoneInfo("America/Sao_Paulo")) + timedelta(minutes=minutos)

    def disparar():
        registro["disparado"] = True
        falar(f"Lembrete: {sobre}.")

    timer = threading.Timer(minutos * 60, disparar)
    timer.daemon = True   # não segura o programa aberto ao encerrar

    registro = {"id": numero, "sobre": sobre, "quando": quando,
                "timer": timer, "disparado": False}
    lembretes.append(registro)
    timer.start()

    return (f"Lembrete {numero} criado para as "
            f"{quando.strftime('%H:%M')} — {sobre}.")


@beta_tool
def listar_lembretes() -> str:
    """Mostra os lembretes que ainda não dispararam.

    Use quando ele perguntar sobre lembretes, timers ou avisos pendentes.
    """
    pendentes = [r for r in lembretes if not r["disparado"]]
    if not pendentes:
        return "Nenhum lembrete pendente."

    linhas = [f"{r['id']}: {r['sobre']}, às {r['quando'].strftime('%H:%M')}"
              for r in pendentes]
    return "Lembretes pendentes: " + "; ".join(linhas) + "."


@beta_tool
def cancelar_lembrete(numero: int) -> str:
    """Cancela um lembrete pendente pelo número.

    Chame listar_lembretes antes se não souber o número.

    Args:
        numero: O número do lembrete, mostrado ao criar ou ao listar.
    """
    for r in lembretes:
        if r["id"] == numero and not r["disparado"]:
            r["timer"].cancel()
            r["disparado"] = True   # some da lista de pendentes
            return f"Lembrete {numero} cancelado — era sobre {r['sobre']}."
    return f"Não há lembrete pendente com o número {numero}."


# -----------------------------------------------------------------------------
# CONTROLE DO COMPUTADOR
# -----------------------------------------------------------------------------
# Volume por simulação das teclas de mídia do teclado: funciona em qualquer
# Windows sem instalar nada. Cada toque mexe 2%, então mudamos de dois em dois.
_VK_MUDO, _VK_BAIXAR, _VK_SUBIR = 0xAD, 0xAE, 0xAF


def _teclar(codigo: int, vezes: int = 1) -> None:
    """Simula o toque numa tecla de mídia do teclado."""
    for _ in range(vezes):
        ctypes.windll.user32.keybd_event(codigo, 0, 0, 0)   # pressiona
        ctypes.windll.user32.keybd_event(codigo, 0, 2, 0)   # solta


@beta_tool
def ajustar_volume(direcao: str, quanto: int = 20) -> str:
    """Aumenta, diminui ou muda o volume do computador.

    Use para "aumenta o som", "abaixa o volume", "muta", "tira o mudo".

    Args:
        direcao: "aumentar", "diminuir" ou "mudo" (mudo também tira o mudo).
        quanto: De quantos por cento mexer. Ignorado quando direcao é "mudo".
    """
    direcao = direcao.lower().strip()
    passos = max(1, min(50, quanto)) // 2   # cada toque mexe ~2%

    if direcao.startswith("aum"):
        _teclar(_VK_SUBIR, passos)
        return f"Volume aumentado em cerca de {passos * 2}%."
    if direcao.startswith(("dim", "abai", "bai")):
        _teclar(_VK_BAIXAR, passos)
        return f"Volume reduzido em cerca de {passos * 2}%."
    if direcao.startswith(("mud", "mut", "sil")):
        _teclar(_VK_MUDO)
        return "Mudo alternado."

    return f"Não entendi a direção '{direcao}'. Use aumentar, diminuir ou mudo."


@beta_tool
def bloquear_computador() -> str:
    """Bloqueia a tela, exigindo a senha para voltar.

    Use para "bloqueia o pc", "tranca a tela", "vou sair".
    Não fecha nada — tudo continua aberto por trás.
    """
    try:
        ctypes.windll.user32.LockWorkStation()
        return "Computador bloqueado."
    except Exception as e:
        return f"Não consegui bloquear: {e}"


@beta_tool
def desligar_computador(cancelar: bool = False) -> str:
    """Desliga o computador depois de um minuto de espera.

    Use para "desliga o pc", "desligar o computador". Atenção: isso encerra
    o próprio assistente. NÃO use quando ele disser só "tchau" ou
    "desliga" sozinho — aí ele quer encerrar a conversa, não a máquina.

    O minuto de espera é proposital: dá tempo de desistir. Para desistir,
    chame de novo com cancelar=True.

    Args:
        cancelar: True desfaz um desligamento já agendado.
    """
    try:
        if cancelar:
            subprocess.run(["shutdown", "/a"], capture_output=True)
            return "Desligamento cancelado."

        subprocess.run(["shutdown", "/s", "/t", "60"], capture_output=True)
        return ("O computador vai desligar em um minuto. "
                "Peça para cancelar se mudar de ideia.")
    except Exception as e:
        return f"Não consegui executar o desligamento: {e}"


# -----------------------------------------------------------------------------
# YOUTUBE MUSIC
# -----------------------------------------------------------------------------
# O YouTube Music não tem API oficial de controle. O que funciona:
#
#   TOCAR   — a ytmusicapi busca a música e devolve o videoId. Abrimos a URL
#             exata no navegador, que já começa a tocar. Busca não exige
#             login nenhum.
#   CONTROLAR — as teclas de mídia do teclado. O Windows entrega essas teclas
#             para o programa que estiver tocando som, e o navegador se
#             registra como tal. Por isso pausar e pular funcionam sem
#             qualquer integração — é o mesmo caminho do botão do teclado.

_ytmusic = None  # criado na primeira busca, reaproveitado depois

# Teclas de mídia do teclado (as mesmas que existem fisicamente)
_VK_PROXIMA, _VK_ANTERIOR = 0xB0, 0xB1
_VK_PARAR, _VK_PLAY_PAUSE = 0xB2, 0xB3


@beta_tool
def tocar_musica(busca: str) -> str:
    """Procura uma música no YouTube Music e começa a tocar.

    Use para "toca alguma coisa do AC/DC", "põe Back in Black",
    "quero ouvir MPB". Passe o que ele pediu, com artista se citou.

    Args:
        busca: Música, artista ou estilo. Ex: "Back in Black AC/DC".
    """
    global _ytmusic

    try:
        if _ytmusic is None:
            from ytmusicapi import YTMusic
            _ytmusic = YTMusic()

        resultados = _ytmusic.search(busca, filter="songs", limit=1)
    except Exception as e:
        # Sem internet, API mudou, biblioteca faltando... cai pra busca comum
        webbrowser.open(
            f"https://music.youtube.com/search?q={quote_plus(busca)}")
        return (f"Não consegui buscar direto ({e}). "
                f"Abri a busca por '{busca}' no YouTube Music.")

    if not resultados:
        return f"Não encontrei nada para '{busca}' no YouTube Music."

    musica = resultados[0]
    artistas = ", ".join(a["name"] for a in musica.get("artists", []))

    webbrowser.open(f"https://music.youtube.com/watch?v={musica['videoId']}")

    de_quem = f" de {artistas}" if artistas else ""
    return f"Tocando '{musica['title']}'{de_quem} no YouTube Music."


@beta_tool
def controlar_musica(acao: str) -> str:
    """Pausa, retoma ou troca a música que está tocando.

    Funciona com o YouTube Music no navegador e com qualquer outro tocador,
    porque usa as teclas de mídia do teclado.

    Atenção: pausar e continuar são a MESMA tecla, que alterna entre os dois.
    Pedir para pausar algo que já está pausado faz voltar a tocar.

    Args:
        acao: "pausar", "continuar", "proxima" ou "anterior".
    """
    acao = acao.lower().strip()

    if acao.startswith(("paus", "continu", "retom", "toc", "play")):
        _teclar(_VK_PLAY_PAUSE)
        return "Play/pause acionado."
    if acao.startswith(("prox", "próx", "pul", "next", "avan")):
        _teclar(_VK_PROXIMA)
        return "Pulei para a próxima."
    if acao.startswith(("ant", "volt", "prev")):
        _teclar(_VK_ANTERIOR)
        return "Voltei para a anterior."
    if acao.startswith(("par", "stop")):
        _teclar(_VK_PARAR)
        return "Reprodução parada."

    return (f"Não entendi '{acao}'. "
            f"Use pausar, continuar, proxima ou anterior.")


# -----------------------------------------------------------------------------
# PESQUISA NA WEB
# -----------------------------------------------------------------------------
# Até aqui o assistente só sabia ABRIR uma busca no navegador — quem lia era
# o senhor. Estas duas ferramentas deixam ele mesmo ler e responder.
#
# A abordagem é adaptada do OpenJarvis (Apache 2.0), que resolve o mesmo
# problema em src/openjarvis/tools/web_search.py: DuckDuckGo para achar,
# httpx para baixar, e limpeza por expressão regular para virar texto.
# O DuckDuckGo não pede chave de API nenhuma.

# Endereços que o assistente nunca deve buscar. Sem isto, um comando mal
# reconhecido poderia fazer ele acessar serviços da sua própria máquina ou
# da sua rede local — o modelo escolhe a URL, então a trava fica aqui.
_HOSTS_PROIBIDOS = ("localhost", "127.", "0.0.0.0", "10.", "192.168.",
                    "169.254.", "[::1]", "172.16.", "172.17.", "172.18.",
                    "172.19.", "172.2", "172.30.", "172.31.")


def _endereco_seguro(url: str) -> bool:
    """Recusa endereços internos e protocolos que não sejam http(s)."""
    endereco = url.strip().lower()
    if not endereco.startswith(("http://", "https://")):
        return False

    dominio = endereco.split("://", 1)[1].split("/", 1)[0]
    return not any(dominio.startswith(p) for p in _HOSTS_PROIBIDOS)


@beta_tool
def pesquisar_na_web(busca: str, quantidade: int = 5) -> str:
    """Pesquisa na internet e LÊ os resultados, em vez de só abrir o navegador.

    Use quando ele quiser saber de algo que você não sabe: notícia
    recente, preço, resultado de jogo, documentação, qualquer coisa posterior
    ao seu conhecimento. Devolve título, endereço e resumo de cada resultado.

    Se um resumo não bastar para responder, chame ler_pagina no endereço mais
    promissor para ver o conteúdo completo.

    Para simplesmente ABRIR a busca no navegador dele, use
    pesquisar_no_google.

    Args:
        busca: O que procurar.
        quantidade: Quantos resultados trazer, de 1 a 8.
    """
    try:
        from ddgs import DDGS
        achados = list(DDGS().text(busca, max_results=max(1, min(8, quantidade))))
    except Exception as e:
        return f"Não consegui pesquisar agora: {e}"

    if not achados:
        return f"Nenhum resultado para '{busca}'."

    partes = []
    for r in achados:
        partes.append(
            f"[{r.get('title', 'sem título')}]\n"
            f"{r.get('href', '')}\n"
            f"{r.get('body', '')}"
        )
    return "\n\n".join(partes)


def _ler_wikipedia(url: str) -> str | None:
    """
    Lê um artigo da Wikipédia pela API oficial.

    Devolve None quando o endereço não é da Wikipédia, para o chamador
    seguir pelo caminho normal.
    """
    encontrado = re.match(
        r"https?://([a-z\-]+)\.wikipedia\.org/wiki/(.+)", url.strip(), re.I)
    if not encontrado:
        return None

    idioma, titulo = encontrado.group(1), encontrado.group(2).split("#")[0]

    try:
        import httpx
        resposta = httpx.get(
            f"https://{idioma}.wikipedia.org/w/api.php",
            params={"action": "query", "prop": "extracts", "explaintext": "1",
                    "format": "json", "redirects": "1", "titles": unquote(titulo)},
            # A política da Wikipédia exige que o User-Agent identifique
            # quem está chamando E traga um contato. Sem o endereço do
            # projeto ela devolve 403, mesmo sendo a API pública.
            headers={"User-Agent": (
                "Jarvis/1.0 (assistente pessoal; "
                "https://github.com/pedroheichler/J.A.R.V.I.S)"
            )},
            follow_redirects=True,
            timeout=20.0,
        )
        resposta.raise_for_status()
        paginas = resposta.json()["query"]["pages"]
        texto = next(iter(paginas.values())).get("extract", "").strip()
    except Exception as e:
        return f"Não consegui ler o artigo da Wikipédia: {e}"

    if not texto:
        return "Não encontrei esse artigo na Wikipédia."

    LIMITE = 6000
    return texto[:LIMITE] + (" [...texto cortado]" if len(texto) > LIMITE else "")


@beta_tool
def ler_pagina(url: str) -> str:
    """Abre um endereço e devolve o texto da página, sem o HTML.

    Use depois de pesquisar_na_web, quando o resumo do resultado não bastar
    e você precisar do conteúdo inteiro para responder direito.

    Args:
        url: Endereço completo, começando com http:// ou https://.
    """
    if not _endereco_seguro(url):
        return "Só posso abrir endereços públicos que comecem com http ou https."

    # A Wikipédia recusa o httpx mesmo com cabeçalho de navegador — ela
    # reconhece a assinatura da conexão, não o User-Agent. Mas mantém uma API
    # feita para acesso automatizado, que ainda por cima devolve o texto já
    # limpo, sem HTML para raspar.
    texto_wiki = _ler_wikipedia(url)
    if texto_wiki is not None:
        return texto_wiki

    try:
        import httpx
        resposta = httpx.get(
            url.strip(),
            follow_redirects=True,
            timeout=20.0,
            # Um User-Agent de navegador de verdade. Wikipédia e vários
            # outros sites devolvem 403 para agentes que se identificam
            # como robô — inclusive o do próprio OpenJarvis.
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
            },
        )
        resposta.raise_for_status()
    except Exception as e:
        return f"Não consegui abrir a página: {e}"

    if "application/pdf" in resposta.headers.get("content-type", ""):
        return "Esse endereço é um PDF, que eu não consigo ler direto."

    html = resposta.text
    # Fora o que não é conteúdo: scripts e folhas de estilo levam junto o
    # que está dentro deles, senão vira lixo no meio do texto.
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html,
                  flags=re.DOTALL | re.IGNORECASE)
    texto = re.sub(r"<[^>]+>", " ", html)          # tira as tags
    texto = re.sub(r"\s+", " ", texto).strip()     # junta os espaços

    LIMITE = 6000   # o bastante para responder, sem estourar o contexto
    if len(texto) > LIMITE:
        texto = texto[:LIMITE] + " [...texto cortado]"

    return texto or "A página não tinha texto legível."


# -----------------------------------------------------------------------------
# MEMÓRIA — ferramentas
# -----------------------------------------------------------------------------

@beta_tool
def lembrar(fato: str) -> str:
    """Guarda um fato sobre ele para sempre, entre uma sessão e outra.

    Use quando ele contar algo que vale saber daqui a semanas: preferências
    ("prefere respostas curtas"), pessoas ("a irmã dele chama Ana"), rotina
    ("costuma programar de madrugada"), projetos, gostos, decisões tomadas.

    Guarde por iniciativa própria quando a informação aparecer na conversa —
    não espere ele mandar. Mas guarde POUCO e BOM: nada que sirva só para
    esta conversa, nada que já esteja na sua memória, e nada que você possa
    descobrir com outra ferramenta (hora, clima, tarefas do dia).

    Escreva o fato curto e completo em si mesmo, como se outra pessoa fosse
    ler daqui a um ano.

    Args:
        fato: O que guardar. Ex: "Prefere que eu responda em uma frase".
    """
    texto = " ".join(fato.split()).strip(" .")
    if not texto:
        return "Não recebi nada para guardar."
    if len(texto) > 200:
        return "Esse fato é longo demais. Resuma em uma frase."

    # Duplicata exata não vale a pena guardar de novo
    if any(f["texto"].lower() == texto.lower() for f in memoria):
        return "Isso eu já sei."

    if len(memoria) >= MAX_FATOS:
        return (f"Minha memória está cheia ({MAX_FATOS} fatos). "
                f"Escolha algo para eu esquecer antes, com esquecer().")

    numero = max((f["id"] for f in memoria), default=0) + 1
    memoria.append({
        "id": numero,
        "texto": texto,
        "quando": datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%Y-%m-%d"),
    })
    salvar_memoria()
    return f"Guardado ({numero}): {texto}."


@beta_tool
def esquecer(numero: int) -> str:
    """Apaga um fato da memória permanente.

    Use quando ele pedir para esquecer algo, quando um fato guardado
    ficar desatualizado, ou para abrir espaço quando a memória encher.
    Os números aparecem na lista de memória do seu contexto.

    Args:
        numero: O número do fato, como aparece na memória.
    """
    for i, f in enumerate(memoria):
        if f["id"] == numero:
            removido = memoria.pop(i)
            salvar_memoria()
            return f"Esquecido: {removido['texto']}."
    return f"Não tenho nada guardado com o número {numero}."


# Lista entregue ao Claude a cada chamada. Para criar uma ferramenta nova,
# escreva a função com @beta_tool acima e acrescente o nome dela aqui — não
# é preciso mexer no system prompt nem em mais nada.
FERRAMENTAS = [
    abrir_aplicativo,
    abrir_site,
    pesquisar_no_youtube,
    pesquisar_no_google,
    abrir_pasta_de_projeto,
    hora_e_clima,
    tarefas_de_hoje,
    criar_lembrete,
    listar_lembretes,
    cancelar_lembrete,
    ajustar_volume,
    bloquear_computador,
    desligar_computador,
    tocar_musica,
    controlar_musica,
    pesquisar_na_web,
    ler_pagina,
    lembrar,
    esquecer,
]


# =============================================================================
# PROCESSAMENTO DO COMANDO
# =============================================================================

def processar_comando(texto_usuario: str) -> None:
    """
    Manda o comando pro Claude, executa as ferramentas que ele pedir e fala
    a resposta final.

    O tool_runner cuida do ciclo inteiro: chama a API, vê que o Claude quer
    usar ferramentas, executa as funções, devolve os resultados e repete até
    o Claude parar de pedir ferramentas. `until_done()` roda tudo isso e
    entrega só a mensagem final.

    max_iterations=8 é uma trava de segurança: mesmo que algo dê errado, o
    ciclo não roda pra sempre.
    """
    global historico

    # O contexto do momento vai junto da PERGUNTA, não do system prompt.
    # Motivo: o cache de prompt casa por prefixo. Como o system prompt vem
    # antes de tudo, colocar a hora lá dentro mudaria o prefixo a cada
    # minuto e jogaria o cache fora — que é justamente onde está o dinheiro,
    # já que o prompt e as sete ferramentas são reenviados a cada chamada.
    pergunta = f"{montar_contexto()}\n\n{texto_usuario}"

    # Histórico anterior + a pergunta nova. Só gravamos no `historico` depois
    # que der certo — senão uma falha de rede deixaria uma pergunta órfã.
    mensagens = historico + [{"role": "user", "content": pergunta}]

    try:
        runner = client.beta.messages.tool_runner(
            model=MODELO,
            # O teto cobre o raciocínio E a resposta juntos. Como o modelo
            # pensa antes de responder, um teto apertado corta a fala no meio.
            max_tokens=3000,
            # effort regula quanto ele raciocina antes de falar. "medium"
            # equilibra: pensa o suficiente pra responder bem, sem a espera
            # que se sente de ouvido. Ajustável no config.json.
            # Vai só para os modelos que aceitam — ver MODELO_ACEITA_ESFORCO.
            **({"output_config": {"effort": ESFORCO}}
               if MODELO_ACEITA_ESFORCO else {}),
            # Fixo, palavra por palavra, em todas as chamadas — é o que
            # permite o cache funcionar. O que muda vai na pergunta.
            #
            # A marca de cache fica AQUI, no system, e não no topo da
            # chamada. As ferramentas são enviadas antes do system, então
            # esta marca guarda as duas coisas — e só elas. No topo, ela
            # cairia no último bloco, que é a pergunta: como a pergunta muda
            # a cada comando, o cache seria reescrito toda vez (a 125% do
            # preço) em vez de reaproveitado (a 10%).
            system=[{
                "type": "text",
                "text": SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }],
            tools=FERRAMENTAS,
            messages=mensagens,
            max_iterations=8,
        )
        resposta = runner.until_done()
    except anthropic.APIError as e:
        print(f"[ERRO] Falha na API da Anthropic: {e}")
        falar("Não consegui completar o pedido.")
        return

    # A resposta final pode vir em vários blocos de texto — junta todos.
    # Blocos que não são de texto (tool_use, por exemplo) são ignorados aqui.
    texto_final = "".join(
        bloco.text for bloco in resposta.content if bloco.type == "text"
    ).strip()

    if not texto_final:
        texto_final = "Feito."

    falar(texto_final)

    # Guarda só o texto da conversa (pergunta e resposta falada). Os blocos
    # de tool_use/tool_result ficam de fora de propósito: manter o histórico
    # como pares user/assistant simples deixa o corte abaixo trivial e seguro.
    historico.append({"role": "user", "content": texto_usuario})
    historico.append({"role": "assistant", "content": texto_final})

    # Descarta as trocas mais antigas. Como sempre gravamos em pares, cortar
    # um número par pelo fim garante que o histórico continue começando com
    # "user" — que é o que a API exige.
    if len(historico) > MAX_TROCAS * 2:
        historico = historico[-(MAX_TROCAS * 2):]


def buscar_tarefas_hoje() -> str:
    """
    Busca tarefas de hoje no Supabase (Kronos) e retorna texto para o Jarvis falar.
    Filtra por date = hoje e status = pending.
    """
    if not supabase_client:
        return "Não consegui conectar ao Kronos. Verifique as credenciais do Supabase."

    try:
        # ZoneInfo em vez de um deslocamento fixo de -3: se o horário de
        # verão voltar algum dia, o fuso se ajusta sozinho. É o mesmo que o
        # resto do arquivo já usava.
        hoje = datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%Y-%m-%d")

        resposta = (
            supabase_client.table("tasks")
            .select("title, priority, time, status")
            .eq("user_id", SUPABASE_USER_ID)
            .eq("date", hoje)
            .eq("status", "pending")
            .order("time")
            .execute()
        )

        tarefas = resposta.data

        if not tarefas:
            return "Nenhuma tarefa pendente para hoje. Agenda limpa."

        total = len(tarefas)
        alta = [t for t in tarefas if t.get("priority") == "high"]

        texto = f"Você tem {total} tarefa{'s' if total > 1 else ''} pendente{'s' if total > 1 else ''} hoje. "

        if alta:
            texto += f"{len(alta)} de alta prioridade: "
            texto += ", ".join(t["title"] for t in alta[:3])
            texto += ". "

        outras = [t for t in tarefas if t.get("priority") != "high"][:3]
        if outras:
            texto += "Demais tarefas: "
            texto += ", ".join(t["title"] for t in outras)
            texto += "."

        return texto

    except Exception as e:
        print(f"[ERRO] Supabase: {e}")
        return "Não consegui acessar o Kronos no momento."


def bom_dia_jarvis() -> str:
    """
    Monta a saudação do Jarvis com hora real de Brasília e clima de Goiânia.
    Usa wttr.in — grátis, sem API key.
    """
    # Hora atual em Brasília
    agora = datetime.now(ZoneInfo("America/Sao_Paulo"))
    hora = agora.strftime("%H:%M")

    # Saudação baseada no horário
    h = agora.hour
    if 5 <= h < 12:
        saudacao = "Bom dia"
    elif 12 <= h < 18:
        saudacao = "Boa tarde"
    else:
        saudacao = "Boa noite"

    # Clima via wttr.in — cidade configurável no config.json
    try:
        url = f"https://wttr.in/{quote_plus(CIDADE_CLIMA)}?format=j1"
        with urllib.request.urlopen(url, timeout=5) as r:
            dados = json.loads(r.read())

        temp = dados["current_condition"][0]["temp_C"]
        sensacao = dados["current_condition"][0]["FeelsLikeC"]
        descricao_cod = int(dados["current_condition"][0]["weatherCode"])
        chuva_mm = dados["current_condition"][0]["precipMM"]

        # Traduz código de clima para português
        if descricao_cod in [113]:
            tempo = "céu limpo"
        elif descricao_cod in [116, 119, 122]:
            tempo = "nublado"
        elif descricao_cod in [176, 263, 266, 293, 296, 299, 302, 305, 308]:
            tempo = "com chuva"
        elif descricao_cod in [200, 386, 389]:
            tempo = "com trovoadas"
        else:
            tempo = "parcialmente nublado"

        vai_chover = float(chuva_mm) > 0.5
        previsao = "Há previsão de chuva." if vai_chover else "Sem previsão de chuva."

        clima = f"{temp} graus em {CIDADE_CLIMA}, {tempo}. {previsao}"
    except Exception:
        clima = "Não consegui obter o clima no momento."

    return f"{saudacao}. São {hora}, horário de Brasília. {clima}"


def eh_comando_saida(texto: str) -> bool:
    """
    Verifica se o usuário quer encerrar o programa.

    Compara a FRASE INTEIRA, não pedaço dela. Antes isso usava
    `palavra in texto`, o que fazia "fechar o chrome" e "desligar o monitor"
    encerrarem o Jarvis — porque "fechar" e "desligar" apareciam dentro deles.

    Por isso "fechar"/"desligar" sozinhos não estão na lista: são ambíguos.
    Só contam quando o usuário diz explicitamente que é o Jarvis.
    """
    FRASES_SAIDA = {
        "sair", "sai", "encerrar", "encerra", "exit", "quit",
        "tchau", "xau", "adeus", "falou", "até mais", "ate mais",
        "fechar jarvis", "fecha o jarvis", "fechar o jarvis",
        "desligar jarvis", "desliga o jarvis", "desligar o jarvis",
        "encerrar jarvis", "encerra o jarvis",
    }

    # Tira espaços das pontas e pontuação (ex: "tchau!" vira "tchau")
    texto_limpo = texto.lower().strip().strip(".,!?;:")
    return texto_limpo in FRASES_SAIDA


# =============================================================================
# PALAVRA DE ATIVAÇÃO (wake word)
# =============================================================================
# Sem isso o assistente reage a tudo que ouve. Com isso ele só age quando é
# chamado pelo nome — como a Alexa.
# A lista de palavras vem do config.json (ver PALAVRAS_ATIVACAO lá em cima).

def separar_em_palavras(texto: str) -> list[str]:
    """Quebra a frase em palavras minúsculas, sem pontuação."""
    limpas = (p.strip(" ,.!?;:\"'") for p in texto.lower().split())
    return [p for p in limpas if p]


def achar_ativacao(palavras: list[str]) -> tuple[int, int, float] | None:
    """
    Procura o nome do assistente na frase, tolerando erro de transcrição.

    Compara por SEMELHANÇA, não por igualdade. O reconhecimento de voz erra
    nomes próprios o tempo todo, e ficar catalogando grafia por grafia no
    config.json é enxugar gelo: "alfred" pode voltar como "alfredo",
    "alfrede", "aufredi", "au fred"...

    SequenceMatcher dá uma nota de 0 a 1 pra quanto dois textos se parecem.
    Acima de LIMIAR_ATIVACAO consideramos que é o nome.

    Devolve (índice inicial, índice final, nota) do trecho que casou, ou None.
    Suporta nome com mais de uma palavra ("sexta feira") comparando janelas
    do tamanho certo.
    """
    melhor = None

    for alvo in PALAVRAS_ATIVACAO:
        tamanho = len(alvo.split())

        # Nome muito curto ("l", "ok") exige igualdade exata. Semelhança de
        # uma ou duas letras não significa nada: "l" casaria com "a", "e",
        # "é", "lá" e metade do dicionário.
        exigir_exato = len(alvo) < TAMANHO_MINIMO_SEMELHANCA

        for i in range(len(palavras) - tamanho + 1):
            trecho = " ".join(palavras[i:i + tamanho])

            if exigir_exato:
                nota = 1.0 if trecho == alvo else 0.0
            else:
                nota = SequenceMatcher(None, trecho, alvo).ratio()

            if nota >= LIMIAR_ATIVACAO and (melhor is None or nota > melhor[2]):
                melhor = (i, i + tamanho, nota)

    return melhor


def melhor_semelhanca(texto: str) -> tuple[str, float]:
    """
    Qual palavra da frase mais se parece com o nome, e o quanto.

    Usada só para diagnóstico: quando a ativação não casa, o terminal mostra
    o que chegou perto. Assim dá pra ajustar o limiar ou acrescentar a
    grafia certa no config.json sem ficar no escuro.
    """
    palavras = separar_em_palavras(texto)
    campeao, nota_campeao = "", 0.0

    for alvo in PALAVRAS_ATIVACAO:
        tamanho = len(alvo.split())
        for i in range(len(palavras) - tamanho + 1):
            trecho = " ".join(palavras[i:i + tamanho])
            nota = SequenceMatcher(None, trecho, alvo).ratio()
            if nota > nota_campeao:
                campeao, nota_campeao = trecho, nota

    return campeao, nota_campeao

def separar_palavras(texto: str) -> set[str]:
    """
    Quebra o texto em palavras, sem pontuação e em minúsculas.

    A pontuação precisa sair porque o Jarvis fala "senhor." e o
    reconhecimento devolve "senhor" — comparar direto nunca casaria.
    """
    limpo = "".join(
        c if (c.isalnum() or c.isspace()) else " " for c in texto.lower()
    )
    return set(limpo.split())


def parece_eco(ouvido: str) -> bool:
    """
    Diz se o que o microfone captou é a própria voz do Jarvis voltando.

    O alto-falante e o microfone estão na mesma sala, então tudo que o Jarvis
    fala ele também escuta. Isso vira um loop: ele responde algo que contém
    "Jarvis", o microfone capta, a palavra de ativação dispara de novo, ele
    responde outra vez — e assim para sempre.

    A comparação é por palavras, não por texto exato, porque o reconhecimento
    quase nunca devolve a frase idêntica ao que foi falado. Se a maioria das
    palavras ouvidas estava na última resposta, é eco.

    (Um microfone com cancelamento de eco por hardware resolveria isso na
    origem. Isto aqui é o remendo em software.)
    """
    if not ultima_fala:
        return False

    palavras_ouvidas = separar_palavras(ouvido)
    if not palavras_ouvidas:
        return False

    # Com a palavra de ativação ligada, uma palavra só é pouco pra decidir:
    # bloquear aí impediria um "L" legítimo dito logo depois de uma resposta
    # que continha o nome. Sem a palavra de ativação essa proteção não faz
    # sentido, e qualquer fragmento do próprio texto pode reiniciar o ciclo —
    # então ali vale filtrar até fragmentos de uma palavra.
    if EXIGIR_NOME and len(palavras_ouvidas) < 2:
        return False

    palavras_ditas = separar_palavras(ultima_fala)
    proporcao = len(palavras_ouvidas & palavras_ditas) / len(palavras_ouvidas)

    return proporcao >= 0.6


def ouvir_teclado(fila: queue.Queue) -> None:
    """
    Thread que lê o teclado e entrega os comandos pela fila.

    Roda em paralelo com o microfone. Antes o teclado era lido no meio do
    loop principal, com input() bloqueante — o que travava a escuta enquanto
    esperava alguém digitar. Numa thread, os dois funcionam juntos: dá pra
    falar ou digitar, o que vier primeiro.
    """
    while True:
        try:
            texto = input()
        except (EOFError, KeyboardInterrupt):
            fila.put(None)  # None = pedido de encerramento
            return

        texto = texto.strip()
        if texto:
            fila.put(texto)


def extrair_comando_apos_ativacao(texto: str) -> str | None:
    """
    Separa a palavra de ativação do comando que vem depois dela.

    O nome pode estar em qualquer lugar da frase — na fala real ele aparece
    tanto no começo ("Alfred, bom dia") quanto no fim ("Bom dia, Alfred").
    Por isso a função REMOVE o nome e devolve o que sobrou dos dois lados,
    em vez de pegar só o que vem depois.

    Três resultados possíveis:
      "alfred abre o chrome"  -> "abre o chrome"  (chamou e já mandou)
      "bom dia alfred"        -> "bom dia"        (nome no fim)
      "alfred"                -> ""               (só chamou)
      "abre o chrome"         -> None             (não falou comigo)

    A diferença entre "" e None importa: string vazia significa que o senhor
    chamou e o Jarvis deve perguntar o que quer; None significa que a frase
    não era dirigida a ele e deve ser descartada em silêncio.
    """
    palavras = separar_em_palavras(texto)
    if not palavras:
        return None

    achado = achar_ativacao(palavras)
    if achado is None:
        return None

    inicio, fim, _ = achado
    return " ".join(palavras[:inicio] + palavras[fim:])


# =============================================================================
# DETECÇÃO DE PALMA
# =============================================================================

# Músicas do AC/DC para tocar aleatoriamente a cada palma
ACDC_MUSICAS = [
    ("Back in Black",    "https://www.youtube.com/watch?v=pAgnJDJN4VA"),
    ("Thunderstruck",    "https://www.youtube.com/watch?v=v2AC41dglnM"),
    ("Highway to Hell",  "https://www.youtube.com/watch?v=l482T0yNkeo"),
    ("Shoot to Thrill",  "https://www.youtube.com/watch?v=Co_G0TgSbhI"),
    ("Hells Bells",      "https://www.youtube.com/watch?v=etAIpkdhU9Q"),
]

class DetectorDePalma:
    """
    Distingue palma de fala pelo FORMATO do som, não só pelo volume.

    Uma palma é um transiente: sai do silêncio, estoura e some — tudo em
    menos de 100 ms. Fala é sustentada: o volume fica alto por vários
    décimos de segundo seguidos, e cai só nas pausas entre as palavras.

    A versão antiga olhava apenas "o volume passou do limiar?". Como o
    intervalo entre duas palavras faladas (0,1 s a 0,8 s) é exatamente a
    janela usada para "duas palmas", qualquer frase disparava a música.

    Por isso um estouro só conta como palma quando cumpre as DUAS condições:
      1. vem depois de um silêncio (a fala emenda uma sílaba na outra)
      2. termina rápido (a fala se sustenta por muito mais tempo)

    A classe é separada da captura de áudio de propósito: assim dá para
    testar a lógica com sequências de volume sem precisar de microfone.
    """

    def __init__(self, limiar: float, chunk_s: float,
                 janela: float, cooldown: float):
        self.LIMIAR = limiar
        # Histerese: para SAIR do estouro exigimos um volume bem menor do que
        # para ENTRAR. Sem isso o volume fica oscilando em torno do limiar.
        self.LIMIAR_BAIXO = limiar * 0.4
        self.JANELA = janela
        self.COOLDOWN = cooldown

        # Um estouro de até ~120 ms é transiente (palma). Mais que isso é fala.
        self.MAX_CHUNKS_BURST = max(1, int(0.12 / chunk_s))
        # Exige ~150 ms de silêncio antes do estouro.
        self.MIN_CHUNKS_SILENCIO = max(1, int(0.15 / chunk_s))

        self.chunks_silencio = self.MIN_CHUNKS_SILENCIO
        self.em_burst = False
        self.chunks_burst = 0
        self.inicio_burst = 0.0
        # -inf = "nunca aconteceu". Zerar aqui faria o cooldown bloquear os
        # primeiros segundos sempre que a base de tempo começasse perto de zero.
        self.ultima_palma = float("-inf")
        self.ultimo_disparo = float("-inf")

    def processa(self, volume: float, agora: float) -> bool:
        """Consome um pedaço de áudio. Devolve True no par de palmas."""
        if self.em_burst:
            if volume > self.LIMIAR_BAIXO:
                self.chunks_burst += 1
                if self.chunks_burst > self.MAX_CHUNKS_BURST:
                    # Comprido demais: é fala ou ruído contínuo. Descarta.
                    self.em_burst = False
                    self.chunks_silencio = 0
                return False

            # Acabou dentro do tempo — transiente confirmado
            self.em_burst = False
            self.chunks_silencio = 0
            return self._registrar(self.inicio_burst)

        if volume > self.LIMIAR:
            if self.chunks_silencio >= self.MIN_CHUNKS_SILENCIO:
                self.em_burst = True
                self.chunks_burst = 1
                self.inicio_burst = agora
            else:
                # Estouro sem silêncio antes: fala emendada. Ignora.
                self.chunks_silencio = 0
            return False

        if volume < self.LIMIAR_BAIXO:
            self.chunks_silencio += 1
        else:
            self.chunks_silencio = 0
        return False

    def _registrar(self, quando: float) -> bool:
        """Guarda a palma e avisa quando fecharam duas dentro da janela."""
        if quando - self.ultimo_disparo < self.COOLDOWN:
            return False

        intervalo = quando - self.ultima_palma
        if 0.08 < intervalo < self.JANELA:
            self.ultima_palma = float("-inf")   # par consumido, recomeça
            self.ultimo_disparo = quando
            return True

        self.ultima_palma = quando
        return False


def detectar_palma():
    """
    Roda em background e monitora o microfone continuamente.
    O callback APENAS detecta e envia para uma fila — nunca executa ações.
    Uma thread separada consome a fila e executa falar() + webbrowser.
    Isso evita conflitos com o sounddevice.

    Para calibrar o limiar no seu microfone, rode com JARVIS_DEBUG_PALMA=1:
    o volume de cada pedaço é impresso, então dá pra ver quanto marca uma
    palma e quanto marca a sua voz.
    """
    CHUNK = 0.01       # 10 ms — resolução fina o bastante pra medir o estouro
    SAMPLE_RATE = 16000
    LIMIAR = 2500      # aumente se disparar com barulho de fundo
    JANELA = 0.8       # tempo máximo entre as duas palmas (segundos)
    COOLDOWN = 4.0     # segundos de bloqueio após tocar música

    DEBUG = os.environ.get("JARVIS_DEBUG_PALMA") == "1"

    fila = queue.Queue()
    detector = DetectorDePalma(LIMIAR, CHUNK, JANELA, COOLDOWN)

    def callback(indata, frames, time_info, status):
        if jarvis_falando.is_set():
            return

        volume = volume_rms(indata)

        if DEBUG and volume > LIMIAR * 0.4:
            print(f"[palma:debug] volume={volume:7.0f} limiar={LIMIAR}")

        if detector.processa(volume, time.time()):
            fila.put("palma")   # envia sinal para a thread executora

    def executor():
        musica_index = 0
        while True:
            try:
                fila.get(timeout=1)
                nome, url = ACDC_MUSICAS[musica_index % len(ACDC_MUSICAS)]
                musica_index += 1
                print(f"\n[Palma detectada] Tocando: {nome}")
                falar(f"Tocando {nome}.")
                time.sleep(2.5)
                webbrowser.open(url)
            except queue.Empty:
                continue

    threading.Thread(target=executor, daemon=True).start()

    try:
        with sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=int(SAMPLE_RATE * CHUNK),
            callback=callback
        ):
            while True:
                time.sleep(0.1)
    except Exception as e:
        print(f"[AVISO] Detecção de palma desativada: {e}")


# =============================================================================
# LOOP PRINCIPAL
# =============================================================================

# =============================================================================
# ABERTURA NO TERMINAL
# =============================================================================
# Se existir uma imagem na pasta, ela é desenhada com CARACTERES coloridos.
# Sem imagem, sai uma moldura com o nome.

def _ligar_cores_no_windows() -> None:
    """
    Destrava as cores ANSI no console do Windows.

    O terminal do Windows nasce sem interpretar códigos de cor — sem isto
    a tela sairia cheia de lixo tipo "[38;2;255m" em vez de cor.
    """
    if platform.system() != "Windows":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        # 7 = saída processada + cores ANSI + quebra de linha automática
        kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
    except Exception:
        pass  # sem cor é feio, mas não impede nada


def _desenhar_imagem(caminho: str, largura: int = 34) -> bool:
    """
    Desenha uma imagem no terminal e diz se conseguiu.

    O truque: cada caractere na tela é mais alto que largo, então uma imagem
    desenhada com um caractere por pixel sai achatada. Usando o meio-bloco
    "▀", pintamos a metade de CIMA com a cor de um pixel e a metade de BAIXO
    com a do pixel seguinte — dois pixels por caractere, e a proporção fica
    correta.
    """
    try:
        from PIL import Image
    except ImportError:
        return False

    try:
        imagem = Image.open(caminho).convert("RGB")
    except Exception:
        return False

    # Altura pela metade porque cada linha de texto carrega 2 pixels
    altura = max(1, int(largura * imagem.height / imagem.width / 2))
    imagem = imagem.resize((largura, altura * 2))
    pixels = imagem.load()

    linhas = []
    for y in range(0, altura * 2, 2):
        linha = []
        for x in range(largura):
            rc, gc, bc = pixels[x, y]        # pixel de cima
            rb, gb, bb = pixels[x, y + 1]    # pixel de baixo
            linha.append(f"\033[38;2;{rc};{gc};{bc}m"
                         f"\033[48;2;{rb};{gb};{bb}m▀")
        linhas.append("".join(linha) + "\033[0m")

    print("\n".join(linhas))
    return True


def _desenhar_moldura(nome: str) -> None:
    """Abertura em texto, para quando não há imagem na pasta."""
    titulo = f"  {nome.upper()}  "
    borda = "═" * (len(titulo) + 2)
    print(f"\033[36m")
    print(f"   ╔{borda}╗")
    print(f"   ║ {titulo} ║")
    print(f"   ╚{borda}╝")
    print("\033[0m")


def mostrar_abertura() -> None:
    """
    Desenha a abertura. Procura uma imagem na pasta do projeto; se achar,
    usa. Basta o senhor jogar um logo.png ali para trocar o visual.
    """
    _ligar_cores_no_windows()

    pasta = os.path.dirname(os.path.abspath(__file__))
    for arquivo in ("logo.png", "logo.jpg", "logo.jpeg", "abertura.png"):
        caminho = os.path.join(pasta, arquivo)
        if os.path.exists(caminho) and _desenhar_imagem(caminho):
            print()
            return

    _desenhar_moldura(NOME_ATIVACAO)


def saudacao_de_abertura() -> str:
    """
    A primeira frase, dita ao ligar.

    Varia com a hora e sorteia o fecho — ouvir exatamente a mesma frase toda
    vez que se liga o programa cansa rápido.
    """
    hora = datetime.now(ZoneInfo("America/Sao_Paulo")).hour

    if 5 <= hora < 12:
        cumprimento = "Bom dia"
    elif 12 <= hora < 18:
        cumprimento = "Boa tarde"
    else:
        cumprimento = "Boa noite"

    fechos = [
        "Tudo bem? Do que você precisa?",
        "Tudo certo? O que manda?",
        "Como você tá? No que eu ajudo?",
        "E aí, o que a gente faz hoje?",
        "Tudo bem por aí? Só falar.",
    ]

    return f"{cumprimento}, {NOME_USUARIO}. {random.choice(fechos)}"


def main():
    """
    Loop principal do Jarvis.

    Lógica:
    1. Tenta capturar voz do microfone
    2. Se não ouvir nada, pede input pelo teclado
    3. Verifica se é comando de saída
    4. Manda pro Claude, que chama as ferramentas necessárias
    5. Volta pro passo 1
    """
    mostrar_abertura()

    # Abre a janela do rosto, se estiver ligada no config.json
    if CONFIG.get("mostrar_rosto", True):
        rosto.iniciar(tamanho=CONFIG.get("tamanho_rosto", 260))

    # Inicia detecção de palma em thread separada (daemon=True: encerra junto com o programa)
    thread_palma = threading.Thread(target=detectar_palma, daemon=True)
    thread_palma.start()

    # Exigir o nome antes de cada comando é mais seguro, mas cansativo.
    # Com "exigir_nome": false no config.json, tudo que ele entender vira
    # comando — o filtro de eco passa a ser a única proteção contra ele
    # responder a si mesmo. A variável de ambiente ainda funciona como
    # atalho para um teste pontual, sem mexer no arquivo.
    usar_wake_word = bool(CONFIG.get("exigir_nome", True))
    if os.environ.get("JARVIS_SEM_WAKE_WORD") == "1":
        usar_wake_word = False

    # Vira False só depois de FALHAS_ATE_DESISTIR erros seguidos de microfone.
    # O teclado continua valendo em qualquer caso.
    microfone_ok = True
    falhas_seguidas = 0

    # Teclado numa thread própria: dá pra digitar mesmo enquanto o microfone
    # está escutando. Antes o input() bloqueava o loop inteiro.
    fila_teclado: queue.Queue = queue.Queue()
    threading.Thread(target=ouvir_teclado, args=(fila_teclado,), daemon=True).start()

    if usar_wake_word:
        falar(f"{saudacao_de_abertura()} Me chama de {NOME_ATIVACAO} quando precisar.")
        print(f"\n  Por voz  : diga o nome na frase — "
              f"\"{NOME_ATIVACAO}, que horas são?\" ou \"bom dia, {NOME_ATIVACAO}\"")
        print(f"  Digitando: escreva o comando e aperte Enter "
              f"(aqui o \"{NOME_ATIVACAO}\" não é necessário)")
        print("  Encerrar : diga \"tchau\" ou aperte Ctrl+C\n")
    else:
        falar(saudacao_de_abertura())
        print("\n  Escuta livre: é só falar, sem precisar chamar pelo nome.")
        print("  Atenção: qualquer conversa perto do microfone vira comando.")
        print("  Para voltar a exigir o nome: \"exigir_nome\": true no config.json")
        print("  Encerrar : diga \"tchau\" ou aperte Ctrl+C\n")

    while True:
        # ----- Captura de entrada -----
        comando = None

        # 1) Alguém digitou enquanto o Jarvis escutava?
        # "" = fila vazia | None = Ctrl+C no teclado | texto = comando
        try:
            digitado = fila_teclado.get_nowait()
        except queue.Empty:
            digitado = ""

        if digitado is None:
            falar("Até mais!")
            break

        if digitado:
            comando = digitado.lower()

        # 2) Senão, escuta o microfone
        if comando is None and microfone_ok:
            try:
                ouvido = ouvir_microfone()
                falhas_seguidas = 0
            except Exception as e:
                # Falha isolada não desliga nada: pode ser áudio curto demais,
                # um formato recusado, a placa engasgando. Só desiste do
                # microfone depois de muitas seguidas — aí sim ele sumiu de
                # verdade (desconectado, ou tomado por outro programa).
                falhas_seguidas += 1
                print(f"[AVISO] Falha ao escutar ({falhas_seguidas}/"
                      f"{FALHAS_ATE_DESISTIR}): {e}")
                ouvido = None

                if falhas_seguidas >= FALHAS_ATE_DESISTIR:
                    print("[Jarvis] Microfone não responde — digite os comandos.")
                    microfone_ok = False

            if not ouvido:
                conferir_silencio()   # ninguém falou — talvez seja hora de calar

            if ouvido:
                marcar_atividade()    # reconheceu algo: volta a se anunciar

                # Descarta a própria voz voltando pelo microfone. Sem isso o
                # Jarvis responde, se escuta, e conversa sozinho pra sempre.
                if parece_eco(ouvido):
                    print("[Jarvis] (ignorando o próprio eco)")
                    continue

                if usar_wake_word:
                    comando = extrair_comando_apos_ativacao(ouvido)

                    if comando is None:
                        # Falaram, mas não com o assistente. Sem esse aviso o
                        # silêncio parece defeito em vez de comportamento.
                        # Mostra o que chegou mais perto do nome e a nota:
                        # se estiver perto do limiar, é só ajustar no config.
                        parecida, nota = melhor_semelhanca(ouvido)
                        print(f"[{NOME_ATIVACAO.capitalize()}] "
                              f"(me chame de '{NOME_ATIVACAO}' primeiro — "
                              f"mais parecido: '{parecida}' {nota:.0%}, "
                              f"preciso de {LIMIAR_ATIVACAO:.0%})")
                        continue

                    if not comando:
                        # Chamou o nome sem mandar comando. Pergunta e escuta.
                        falar("Oi?")
                        comando = ouvir_microfone()
                        if not comando or parece_eco(comando):
                            continue
                else:
                    comando = ouvido

        # Ignora entrada vazia
        if not comando:
            continue

        # ----- Verifica saída -----
        if eh_comando_saida(comando):
            falar("Até mais!")
            break

        # ----- Processa com Claude e executa as ferramentas -----
        # processar_comando faz tudo: chama a API, executa as ferramentas
        # que o Claude pedir e fala a resposta final.
        print(f"[Processando] '{comando}'")
        rosto.mostrar("neutro", "pensando")
        processar_comando(comando)


# =============================================================================
# ENTRY POINT
# =============================================================================
# if __name__ == "__main__": garante que main() só roda quando executamos
# este arquivo diretamente (python jarvis.py), não quando importamos como módulo
if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[Jarvis] Encerrando...")

        # Despedida pela voz OFFLINE, não pela Fish Audio. No Ctrl+C a
        # conexão já está sendo derrubada, e uma chamada de rede aqui trava
        # ou explode num traceback gigante em cima do usuário.
        try:
            engine.say("Até mais!")
            engine.runAndWait()
        except Exception:
            pass  # despedida é enfeite; não vale falhar por causa dela

        sys.exit(0)

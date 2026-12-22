"""
Robô Voox 1956 — sincroniza o Zelo com o Firebase (projeto voox-1956).

Roda no GitHub Actions (.github/workflows/zelo-sync.yml). Faz login no Zelo com um
usuário de leitura, puxa vendas e agendamentos, agrega e grava no Firestore:

  voox_painel/resumo        -> indicadores do painel (faturamento por mês, serviços, etc.)
  voox_reativacao/{cliente} -> lista de clientes sumidas (status de envio é do app)
  voox_dias/{AAAA-MM}       -> movimento dia a dia (filtro de datas do painel)
  voox_confirmacoes/{...}   -> agenda dos próximos dias abertos, para confirmar por WhatsApp
  voox_posatend/{...}       -> quem foi atendida ontem/hoje, para agradecer e pedir avaliação
  voox_oportunidades/{cli}  -> clientes frequentes que nunca fizeram um tipo de serviço
  voox_clientes/{parte}     -> resumo de 12 meses por cliente (aba Clientes), uma vez por dia

Secrets necessários no repositório:
  ZELO_USER, ZELO_PASS   -> login de um usuário do Zelo (de preferência só leitura)
  FIREBASE_SA_VOOX       -> JSON da conta de serviço do projeto voox-1956

Rodar local para teste (sem gravar no Firebase):
  ZELO_USER=... ZELO_PASS=... python robo/zelo_sync.py --dry-run
"""
import os
import re
import sys
import hashlib
import json
import time
import unicodedata
import datetime as dt
from collections import Counter, defaultdict
from zoneinfo import ZoneInfo

import requests

BASE = "https://app.zelo.tec.br"
TZ = ZoneInfo("America/Sao_Paulo")
DRY = "--dry-run" in sys.argv

# Regras da reativação (as mesmas da planilha de novembro/2026)
JANELA_DIAS = 120          # histórico considerado
MIN_DIAS_SUMIDA = 30       # nunca antes de 30 dias sem vir
FATOR_INTERVALO = 1.5      # ...e mais que 1,5x o intervalo habitual da cliente
SERV_EVENTO = re.compile(r"MAQUIAGEM|PENTEADO", re.I)   # quem só vem para evento não entra
EXCLUIR_NOMES = re.compile(os.environ.get("EXCLUIR_NOMES", r"CASA PAGA"), re.I)

STATUS_PAGO = "PAGO"
STATUS_FUTURO = "AGENDADO,AGUARDANDO,EM_ATENDIMENTO"
STATUS_PERDA = "CANCELADO,FALTOU"


def log(*a):
    print(dt.datetime.now(TZ).strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- Zelo

class Zelo:
    def __init__(self, user, pwd):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": "Mozilla/5.0 (VooxRobo; +https://voox1956.com.br)",
            "Accept": "application/json, text/plain, */*",
        })
        self.user, self.pwd = user, pwd

    def login(self):
        self.s.get(BASE + "/login", timeout=30)
        r = self.s.post(BASE + "/api/login", json={"username": self.user, "password": self.pwd}, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"Login no Zelo falhou: HTTP {r.status_code} {r.text[:200]}")
        body = r.json() if r.text else {}
        err = (body.get("content") or {}).get("error")
        if err:
            raise RuntimeError(f"Login no Zelo recusado: {err}")
        redirect = (body.get("content") or {}).get("redirect")
        if redirect:
            self.s.get(redirect if redirect.startswith("http") else BASE + redirect, timeout=30)
        if not self._sessao_ok():
            # usuários com mais de um módulo precisam escolher o módulo do profissional
            self.s.post(BASE + "/selecionar/selecionarmodulo", json={"modulo": "PROFISSIONAL"}, timeout=30)
            if not self._sessao_ok():
                raise RuntimeError("Logou no Zelo, mas a sessão não tem acesso aos dados (verifique o perfil do usuário).")
        log("Login no Zelo ok")

    def _sessao_ok(self):
        r = self.s.get(BASE + "/api/indicador/resumovendas",
                       params={"dataInicial": "2026-01-01T00:00:00", "dataFinal": "2026-01-01T23:59:59"}, timeout=30)
        return r.status_code == 200 and "content" in r.text

    def get(self, path, params=None, tries=4):
        for i in range(tries):
            try:
                r = self.s.get(BASE + path, params=params, timeout=60)
                if r.status_code == 200:
                    return r.json()
                if r.status_code == 401 and i == 0:
                    self.login()
                    continue
                raise RuntimeError(f"HTTP {r.status_code} em {path}")
            except (requests.RequestException, ValueError, RuntimeError) as e:
                if i == tries - 1:
                    raise
                log(f"  tentativa {i + 1} falhou em {path}: {e}; repetindo")
                time.sleep(3 * (i + 1))

    def resumo_vendas(self, ini, fim):
        c = self.get("/api/indicador/resumovendas", {
            "dataInicial": ini.strftime("%Y-%m-%dT00:00:00"),
            "dataFinal": fim.strftime("%Y-%m-%dT23:59:59"),
        })["content"]
        fat = money(c.get("valorVendaTotalFormatado"))
        ticket = money(c.get("mediaComandaFormatado"))
        return {
            "fat": fat,
            "servicos": money((c.get("servicos") or {}).get("valorVendaFormatado")),
            "servQtd": num((c.get("servicos") or {}).get("quantidadeVendida")),
            "produtos": money((c.get("produtos") or {}).get("valorVendaFormatado")),
            "pacotes": money((c.get("pacotesVendidos") or {}).get("valorVendaFormatado")),
            "comissao": money(c.get("custoComissaTotaloFormatado")),
            "custoProdutos": money(c.get("custoProdutosTotalFormatado")),
            "resultado": float(c.get("resultadoGeral") or 0),
            "ticket": ticket,
            "comandas": round(fat / ticket) if ticket else 0,
        }

    def agendamentos(self, ini, fim, status, fields):
        out, page = [], 1
        while True:
            c = self.get("/api/agendamentos/horarios", {
                "clienteId": 0, "profissionalId": 0, "servicoId": 0,
                "data": ini.strftime("%Y-%m-%dT00:00:00"),
                "dataFinal": fim.strftime("%Y-%m-%dT23:59:59"),
                "fields": fields, "statusList": status,
                "ocultarFilaEspera": "true", "ocultarHorarios": "false",
                "rpp": 250, "page": page,
            })["content"]
            lote = c.get("resultList") or []
            if not lote:
                break
            out.extend(lote)
            page += 1
            if page > 400:
                raise RuntimeError("Paginação dos agendamentos não terminou (limite de segurança)")
        return out

    def cliente(self, cid):
        return (self.get(f"/api/clientes/{cid}") or {}).get("content") or {}

    def catalogo(self):
        """preço de tabela por serviço (inclui os marcados como não utilizados, para o histórico)"""
        precos = {}
        for nao_usado in ("N", "S"):
            page = 1
            while page < 30:
                c = self.get("/api/servicos", {"page": page, "rpp": 100, "q": "", "servicoNaoUtilizado": nao_usado,
                                               "fields": "id,valor"})["content"]
                for x in c.get("resultList") or []:
                    precos[str(x.get("id"))] = float(x.get("valor") or 0)
                if not c.get("more"):
                    break
                page += 1
        return precos

    def horario(self):
        """minutos de funcionamento por dia da semana (segunda=0 ... domingo=6)"""
        c = (self.get("/api/configuracoes/0") or {}).get("content") or {}
        nomes = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]
        out = [{"aberto": False, "ini": 0, "fim": 0, "min": 0} for _ in range(7)]
        for h in c.get("horarioFuncionamentos") or []:
            nome = (h.get("diaSemanaStr") or "").strip()
            if nome not in nomes:
                continue
            ini = h.get("abertura") or "T00:00"
            fim = h.get("fechamento") or "T00:00"
            a = int(ini[11:13]) * 60 + int(ini[14:16])
            f = int(fim[11:13]) * 60 + int(fim[14:16])
            out[nomes.index(nome)] = {"aberto": bool(h.get("aberto")), "ini": a, "fim": f,
                                      "min": max(0, f - a) if h.get("aberto") else 0}
        return out

    def aniversariantes(self):
        ids, page = [], 1
        while page < 20:
            c = self.get("/api/clientes/aniversariantessemana", {"page": page, "rpp": 50, "fields": "id"})["content"]
            ids += [str(x.get("id")) for x in c.get("resultList") or [] if x.get("id")]
            if not c.get("more"):
                break
            page += 1
        out = []
        for cid in ids:
            try:
                c = self.cliente(cid)
            except Exception as e:
                log(f"  aniversariante {cid} falhou: {e}")
                continue
            nasc = c.get("dataNascimentoFormatado") or c.get("aniversarioFormatado") or ""
            out.append({"id": cid, "nome": limpa_nome(c.get("nome")), "cel": celular_br(c.get("celular")),
                        "dia": nasc[:5]})
        return out


def money(txt):
    if txt is None:
        return 0.0
    if isinstance(txt, (int, float)):
        return float(txt)
    t = re.sub(r"[^\d.,-]", "", str(txt))
    # o Zelo formata em padrão americano: 250,986.12
    t = t.replace(",", "")
    try:
        return float(t)
    except ValueError:
        return 0.0


def num(txt):
    try:
        return int(re.sub(r"\D", "", str(txt or "0")) or 0)
    except ValueError:
        return 0


def celular_br(raw):
    d = re.sub(r"\D", "", raw or "")
    if d.startswith("55") and len(d) in (12, 13):
        d = d[2:]
    if re.fullmatch(r"[1-9][1-9][6-9]\d{7}", d):     # número antigo sem o 9
        d = d[:2] + "9" + d[2:]
    if not re.fullmatch(r"[1-9][1-9]9\d{8}", d) or re.search(r"(\d)\1{5,}", d):
        return ""
    return d


def limpa_nome(n):
    n = re.sub(r"\*.*$", "", n or "")          # observações da recepção depois de *
    n = re.sub(r"[*,.]+", "", n)
    return re.sub(r"\s+", " ", n).strip()


def limpa_serv(n):
    n = re.sub(r"\*+", "", n or "")
    n = re.sub(r"\s*-\s*$", "", n)
    return re.sub(r"\s+", " ", n).strip()


# ---------------------------------------------------------------- coleta

def coletar(z):
    hoje = dt.datetime.now(TZ).date()
    dados = {"hoje": hoje}

    # Faturamento por mês: 25 meses (12 + mesmo período do ano anterior + mês atual)
    meses = {}
    primeiro = date_add_months(hoje.replace(day=1), -24)
    m = primeiro
    while m <= hoje:
        fim = min(date_add_months(m, 1) - dt.timedelta(days=1), hoje)
        meses[m.strftime("%Y-%m")] = z.resumo_vendas(m, fim)
        m = date_add_months(m, 1)
    dados["meses"] = meses
    # mesmo período do mês atual no ano anterior (para comparar mês em curso)
    ini_ant = date_add_months(hoje.replace(day=1), -12)
    fim_ant = ini_ant.replace(day=min(hoje.day, month_days(ini_ant)))
    dados["mesAtualAnoAnteriorAteHoje"] = z.resumo_vendas(ini_ant, fim_ant)
    log(f"Vendas: {len(meses)} meses")

    ini = hoje - dt.timedelta(days=JANELA_DIAS)
    dados["pagos"] = z.agendamentos(
        ini, hoje, STATUS_PAGO,
        "dataHora,agendamentoMobile,cliente(id,nome),servico(id,nome),profissional(id,nomeAgenda)")
    log(f"Atendimentos pagos ({JANELA_DIAS} dias): {len(dados['pagos'])}")
    dados["precos"] = z.catalogo()
    dados["horario"] = z.horario()
    log(f"Catálogo: {len(dados['precos'])} serviços · horário de funcionamento lido")

    dados["perdas"] = z.agendamentos(hoje - dt.timedelta(days=30), hoje, STATUS_PERDA, "dataHora,status,cliente(id)")
    dados["futuros"] = z.agendamentos(hoje, hoje + dt.timedelta(days=150), STATUS_FUTURO,
                                      "dataHora,duracao,status,cliente(id),servico(id,nome),profissional(nomeAgenda)")
    log(f"Cancelados/faltas 30d: {len(dados['perdas'])} · agendados à frente: {len(dados['futuros'])}")
    return dados


def date_add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    return d.replace(year=d.year + y, month=m + 1, day=1)


def month_days(d):
    return (date_add_months(d, 1) - dt.timedelta(days=1)).day


# ---------------------------------------------------------------- agregação

def montar_resumo(d):
    hoje = d["hoje"]
    pagos = [p for p in d["pagos"] if p.get("dataHora")]
    def dia(p): return dt.date.fromisoformat(p["dataHora"][:10])

    ult30 = [p for p in pagos if (hoje - dia(p)).days < 30]
    ult90 = [p for p in pagos if (hoje - dia(p)).days < 90]

    serv = Counter(limpa_serv((p.get("servico") or {}).get("nome")) for p in ult90 if p.get("servico"))
    prof = Counter(((p.get("profissional") or {}).get("nomeAgenda") or "—").strip() for p in ult30)
    sem = [0] * 7   # segunda=0 ... domingo=6
    for p in ult90:
        sem[dia(p).weekday()] += 1

    clientes30 = {(p.get("cliente") or {}).get("id") for p in ult30 if p.get("cliente")}
    perdas = Counter(p.get("status") for p in d["perdas"])
    futuros7 = [f for f in d["futuros"] if (dt.date.fromisoformat(f["dataHora"][:10]) - hoje).days < 7]

    return {
        "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes"),
        "hoje": hoje.isoformat(),
        "meses": d["meses"],
        "mesAtualAnoAnteriorAteHoje": d["mesAtualAnoAnteriorAteHoje"],
        "kpis30": {
            "atendimentos": len(ult30),
            "clientes": len(clientes30),
            "online": sum(1 for p in ult30 if p.get("agendamentoMobile")),
            "cancelados": perdas.get("CANCELADO", 0),
            "faltas": perdas.get("FALTOU", 0),
            "agendados7d": len(futuros7),
        },
        "servicos90": [{"nome": k, "qtd": v} for k, v in serv.most_common(15)],
        "profissionais30": [{"nome": k, "qtd": v} for k, v in prof.most_common(20)],
        "diasSemana90": sem,
        "horario": d.get("horario") or [],
    }


def montar_reativacao(d):
    hoje = d["hoje"]
    futuros = {(f.get("cliente") or {}).get("id") for f in d["futuros"] if f.get("cliente")}
    por_cli = defaultdict(lambda: {"datas": [], "serv": Counter(), "nome": ""})
    for p in d["pagos"]:
        c = p.get("cliente")
        if not c or not p.get("dataHora"):
            continue
        x = por_cli[c["id"]]
        x["nome"] = c.get("nome") or x["nome"]
        x["datas"].append(p["dataHora"][:10])
        x["serv"][limpa_serv((p.get("servico") or {}).get("nome"))] += 1

    ultima = {}
    candidatas = {}
    for cid, x in por_cli.items():
        ds = sorted(x["datas"])
        ult = dt.date.fromisoformat(ds[-1])
        ultima[cid] = ds[-1]
        n = len(ds)
        if n < 2 or cid in futuros or EXCLUIR_NOMES.search(x["nome"]):
            continue
        principal = x["serv"].most_common(1)[0][0]
        if SERV_EVENTO.search(principal):
            continue
        span = (ult - dt.date.fromisoformat(ds[0])).days
        intervalo = max(7, round(span / (n - 1)))
        dias = (hoje - ult).days
        if dias < max(MIN_DIAS_SUMIDA, FATOR_INTERVALO * intervalo):
            continue
        nome = limpa_nome(x["nome"])
        candidatas[str(cid)] = {
            "nome": nome,
            "primeiro": nome.split(" ")[0].capitalize() if nome else "",
            "ult": ds[-1],
            "n": n,
            "servico": principal,
            "intervalo": intervalo,
            "prioridade": 1 if n >= 3 else 2,
        }
    return candidatas, ultima, futuros


# ---------------------------------------------------------------- Firestore

def firestore_client():
    import firebase_admin
    from firebase_admin import credentials, firestore
    sa = json.loads(os.environ["FIREBASE_SA_VOOX"])
    firebase_admin.initialize_app(credentials.Certificate(sa))
    return firestore.client()


def retorno_reativacao(pagos, precos, enviado_em):
    """atendimentos e valor (preço de tabela) da cliente a partir do dia da mensagem"""
    ini = (enviado_em or "")[:10]
    n, v = 0, 0.0
    for a in pagos:
        if (a.get("dataHora") or "")[:10] >= ini:
            n += 1
            v += precos.get(str((a.get("servico") or {}).get("id")), 0.0)
    return n, round(v, 2)


def gravar(z, db, resumo, candidatas, ultima, futuros, pagos_por_cli=None, precos=None):
    from firebase_admin import firestore
    agora = dt.datetime.now(TZ).isoformat(timespec="minutes")
    col = db.collection("voox_reativacao")
    existentes = {doc.id: doc.to_dict() for doc in col.stream()}
    log(f"Reativação: {len(candidatas)} candidatas · {len(existentes)} já no Firestore")

    # A lista de quem chamar agora vem de voox_reativ_lista (24 meses, gravar_reativ_lista).
    # Aqui ficam só os documentos de quem a recepção já chamou/descartou: o robô marca quem voltou.
    candidatas = {}
    for cid, c in candidatas.items():
        cel = (existentes.get(cid) or {}).get("cel")
        if not cel:
            try:
                cli = z.cliente(cid)
                cel = celular_br(cli.get("celular"))
            except Exception as e:
                log(f"  telefone da cliente {cid} falhou: {e}")
                cel = ""
        c["cel"] = cel

    batch, ops = db.batch(), 0

    def commit_if_full():
        nonlocal batch, ops
        if ops >= 400:
            batch.commit()
            batch, ops = db.batch(), 0

    for cid, c in candidatas.items():
        if not c["cel"]:
            continue
        ex = existentes.get(cid)
        doc = dict(c, ativo=True, atualizadoEm=agora)
        if ex and ex.get("voltou") and not ex.get("ativo"):
            # voltou antes e sumiu de novo: novo ciclo, guarda o histórico
            doc.update({"ciclos": (ex.get("ciclos") or 0) + 1, "enviado": False, "enviadoEm": None,
                        "voltou": False, "voltouEm": None, "voltouTipo": None})
        elif not ex:
            doc.update({"enviado": False, "voltou": False, "descartado": False, "criadoEm": agora})
        batch.set(col.document(cid), doc, merge=True)
        ops += 1
        commit_if_full()

    # quem recebeu mensagem e ainda não voltou: veio ou agendou?
    for cid, ex in existentes.items():
        if not ex.get("enviado") or ex.get("voltou"):
            continue
        upd = {"ativo": False, "atualizadoEm": agora}
        try:
            cid_int = int(cid)
        except ValueError:
            cid_int = cid
        nova = ultima.get(cid_int) or ultima.get(cid)
        if nova and nova > (ex.get("ult") or ""):
            upd.update({"voltou": True, "voltouEm": nova, "voltouTipo": "veio"})
        elif cid_int in futuros or cid in futuros:
            upd.update({"voltou": True, "voltouEm": agora[:10], "voltouTipo": "agendou"})
        else:
            continue
        batch.set(col.document(cid), upd, merge=True)
        ops += 1
        commit_if_full()

    # quanto voltou em atendimentos/R$ quem recebeu mensagem
    if pagos_por_cli is not None:
        for cid, ex in existentes.items():
            if not ex.get("enviado") or not ex.get("enviadoEm"):
                continue
            n, v = retorno_reativacao(pagos_por_cli.get(cid, []), precos or {}, ex.get("enviadoEm"))
            if n != ex.get("retornoAtend") or v != ex.get("retornoValor"):
                batch.set(col.document(cid), {"retornoAtend": n, "retornoValor": v}, merge=True)
                ops += 1
                commit_if_full()

    batch.set(db.collection("voox_painel").document("resumo"), resumo)
    ops += 1
    batch.commit()
    log("Firestore atualizado")


def gravar_aniversariantes(z, db, hoje):
    col = db.collection("voox_aniversarios")
    lista = z.aniversariantes()
    semana = (hoje - dt.timedelta(days=hoje.weekday())).isoformat()
    agora = dt.datetime.now(TZ).isoformat(timespec="minutes")
    atuais = set()
    batch = db.batch()
    for a in lista:
        if not a["nome"]:
            continue
        atuais.add(a["id"])
        batch.set(col.document(a["id"]), {"nome": a["nome"], "primeiro": a["nome"].split(" ")[0].capitalize(),
                                          "cel": a["cel"], "dia": a["dia"], "semana": semana, "ativo": True,
                                          "atualizadoEm": agora}, merge=True)
    for doc in col.where("ativo", "==", True).stream():
        if doc.id not in atuais:
            batch.set(col.document(doc.id), {"ativo": False, "atualizadoEm": agora}, merge=True)
    batch.commit()
    log(f"Aniversariantes da semana: {len(atuais)}")


# ---------------------------------------------------------------- mensagens do dia

def sem_acento(t):
    return unicodedata.normalize("NFD", str(t or "")).encode("ascii", "ignore").decode().upper()


CAMPANHAS = {
    # chave: (nome, regex do que conta como "já faz", regex de quem é público ou None = todas) — sem acento
    "facial":      ("Estética facial", r"LIMPEZA DE PELE|PEELING|MICROAGULH|DRENAGEM FACIAL|NUTRICAO +FACIAL|HYDRA|RADIOFREQ|MASSAGEM +FACIAL|TRATAMENTO FACIAL|DERMAPLAN|REVITALIZ", None),
    "corporal":    ("Estética corporal", r"DRENAGEM LINF|MASSAGEM|LIPO|CORRENTE RUSSA|REIKI|ESFOLIA|BRONZE|MODELADORA|RELAXANTE|PEDRAS QUENTES", None),
    "podologia":   ("Podologia", r"PODOLOG|PODOPROF|ONICO|UNGUEAL|ESPICULO", r"PEDICURE"),
    "cabelo":      ("Cabelo", r"CORTE|ESCOVA|MECHAS|RETOQUE|TINTURA|COLORA|PROGRESSIVA|BABY ?LISS|LAVADO|TONALIZ|LUZES|BALAYAGE|PENTEADO", None),
    "capilar":     ("Tratamento capilar", r"HIDRATA|NUTRICAO CAPILAR|RECONSTRU|CRONOGRAMA|CAUTERIZ|BOTOX|SELAGEM|ETAPA|ACIDIFIC|AMPOLA|TRATAMENTO CAPILAR",
                    r"ESCOVA|CORTE|MECHAS|COLORA|RETOQUE|TINTURA|LUZES|PROGRESSIVA"),
    "sobrancelha": ("Sobrancelha e cílios", r"SOBRANCEL|DESIGN|HENNA|CILIO|LASH|BROW|LAMINACAO", None),
    "depilacao":   ("Depilação", r"DEPILA|CERA |BUCO|AXILA|VIRILHA", None),
    "maos":        ("Manicure e pedicure", r"MANICURE|PEDICURE|ESMALT|SPA DOS PES", None),
    "gel":         ("Unhas em gel", r"GEL|FIBRA|ALONGAMENTO|BLINDAGEM|POSTICA|ACRIL", r"MANICURE|ESMALT"),
    "maquiagem":   ("Maquiagem", r"MAQUIA|MAKE", r"ESCOVA|PENTEADO|SOBRANCEL|CILIO|MECHAS|COLORA"),
}
# serviços que não fazem sentido sugerir (cortesias, retornos, taxas, infantil, masculino)
NAO_SUGERIR = re.compile(r"RETORNO|AVALIA|TAXA|CORTESIA|BRINDE|PACOTE|CREDITO|MANUTEN|INFANTIL|MASCULIN|KIDS|NOIVA|TESTE|^—$")
TAMANHOS = re.compile(r"\b(CURTA|CURTO|MEDIA|MEDIO|LONGA|LONGO|EXTRA|GRANDE|PEQUEN[AO]|FEMININ[AO]|SIMPLES|COMPLET[AO]|[PMG]|\d+)\b")


def base_servico(n):
    """'ESCOVA MEDIA' e 'ESCOVA LONGA' são a mesma coisa para efeito de sugestão"""
    return re.sub(r"\s+", " ", TAMANHOS.sub(" ", sem_acento(n).replace("/", " "))).strip()


EH_CRIANCA = re.compile(r"FILH[OA]|INFANTIL|SOBRINH|AFILHAD", re.I)


def proximos_dias_abertos(hoje, horario, n=2):
    out, d = [], hoje
    while len(out) < n and (d - hoje).days < 10:
        d += dt.timedelta(days=1)
        h = horario[d.weekday()] if horario and len(horario) == 7 else {"aberto": d.weekday() != 6}
        if h.get("aberto"):
            out.append(d)
    return out


class Fones:
    """celular por cliente, buscando no Zelo só uma vez por execução (com limite de buscas novas por rodada)"""
    LIMITE_NOVOS = 250

    def __init__(self, z, conhecidos=None):
        self.z, self.c, self.novos, self.avisou = z, dict(conhecidos or {}), 0, False

    def __call__(self, cid, essencial=True):
        cid = str(cid)
        if cid not in self.c:
            if not essencial and self.novos >= self.LIMITE_NOVOS:
                if not self.avisou:
                    log(f"  limite de {self.LIMITE_NOVOS} buscas de telefone atingido; o resto fica para a próxima rodada")
                    self.avisou = True
                return ""
            self.novos += 1
            try:
                self.c[cid] = celular_br(self.z.cliente(cid).get("celular"))
            except Exception as e:
                log(f"  telefone da cliente {cid} falhou: {e}")
                self.c[cid] = ""
        return self.c[cid]


def _agrupar_por_cliente(ags, data_iso):
    por = {}
    for a in sorted(ags, key=lambda x: x.get("dataHora") or ""):
        c = a.get("cliente") or {}
        if not c.get("id") or (a.get("dataHora") or "")[:10] != data_iso:
            continue
        x = por.setdefault(str(c["id"]), {"nomeZelo": c.get("nome") or "", "itens": [], "confZelo": False})
        x["itens"].append({"hora": a["dataHora"][11:16], "servico": limpa_serv((a.get("servico") or {}).get("nome")),
                           "prof": ((a.get("profissional") or {}).get("nomeAgenda") or "").strip()})
        if a.get("agendamentoConfirmado"):
            x["confZelo"] = True
    return por


def token_nota(doc_id):
    """link da nota de satisfação: fixo para o atendimento e impossível de adivinhar"""
    try:
        seg = json.loads(os.environ.get("FIREBASE_SA_VOOX") or "{}").get("private_key_id") or ""
    except Exception:
        seg = ""
    seg = seg or os.environ.get("ZELO_PASS", "")
    return hashlib.sha256(f"nota|{seg}|{doc_id}".encode()).hexdigest()[:22]


def gravar_mensagens_do_dia(z, db, d, fones):
    hoje = d["hoje"]
    agora = dt.datetime.now(TZ).isoformat(timespec="minutes")
    limite = (hoje - dt.timedelta(days=7)).isoformat()

    # 1) confirmações: próximos 2 dias abertos
    col = db.collection("voox_confirmacoes")
    # cache num documento só: o que já foi gravado (hash) — evita ler centenas de documentos a cada 15 min
    cache_ref = db.collection("voox_cache").document("msgs")
    cache = (cache_ref.get().to_dict() or {}).get("h") or {}
    for k, v in cache.items():
        if len(v) > 2 and v[2]:
            fones.c.setdefault(str(v[3]), v[2])
    cache_mudou = False

    def assinatura(o):
        return hashlib.md5(json.dumps(o, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]

    dias_conf = proximos_dias_abertos(hoje, d.get("horario"))
    batch, ops, total = db.batch(), 0, 0
    for dia in dias_conf:
        ags = z.agendamentos(dia, dia, "AGENDADO,AGUARDANDO",
                             "dataHora,agendamentoConfirmado,cliente(id,nome),servico(nome),profissional(nomeAgenda)")
        por = _agrupar_por_cliente(ags, dia.isoformat())
        pref = f"c:{dia.isoformat()}_"
        existentes = {k[2:]: {"h": v[0], "ativo": v[1]} for k, v in cache.items() if k.startswith(pref)}
        vivos = set()
        for cid, x in por.items():
            nome = limpa_nome(x["nomeZelo"])
            doc_id = f"{dia.isoformat()}_{cid}"
            vivos.add(doc_id)
            total += 1
            novo = {"data": dia.isoformat(), "cliente": cid, "nome": nome,
                    "primeiro": nome.split(" ")[0].capitalize() if nome else "", "cel": fones(cid),
                    "itens": x["itens"], "confZelo": x["confZelo"], "ativo": True}
            hsh = assinatura(novo)
            if (existentes.get(doc_id) or {}).get("h") == hsh:
                continue      # nada mudou: não gasta gravação
            batch.set(col.document(doc_id), dict(novo, atualizadoEm=agora), merge=True)
            cache["c:" + doc_id] = [hsh, True, novo["cel"] or "", cid]; cache_mudou = True
            ops += 1
            if ops >= 400:
                batch.commit(); batch, ops = db.batch(), 0
        # quem desmarcou no Zelo some da lista
        for k, v in existentes.items():
            if k not in vivos and v.get("ativo"):
                batch.set(col.document(k), {"ativo": False, "atualizadoEm": agora}, merge=True); ops += 1
                cache["c:" + k] = [v["h"], False]; cache_mudou = True
    batch.commit()
    log(f"Confirmações: {total} clientes em {', '.join(x.strftime('%d/%m') for x in dias_conf)}")

    # 2) pós-atendimento: atendidas hoje e no último dia aberto antes de hoje
    col = db.collection("voox_posatend")
    col_notas = db.collection("voox_notas")
    try:
        link_google = ((db.collection("voox_config").document("mensagem").get().to_dict() or {}).get("linkAvaliacao") or "").strip()
    except Exception:
        link_google = ""
    datas = sorted({(a.get("dataHora") or "")[:10] for a in d["pagos"]
                    if (a.get("dataHora") or "")[:10] < hoje.isoformat()})[-1:] + [hoje.isoformat()]
    batch, ops, total = db.batch(), 0, 0
    for data_iso in datas:
        for cid, x in _agrupar_por_cliente(d["pagos"], data_iso).items():
            if EH_CRIANCA.search(x["nomeZelo"]):
                continue
            nome = limpa_nome(x["nomeZelo"])
            doc_id = f"{data_iso}_{cid}"
            tk = token_nota(doc_id)
            primeiro = nome.split(" ")[0].capitalize() if nome else ""
            total += 1
            novo = {"data": data_iso, "cliente": cid, "nome": nome, "primeiro": primeiro, "cel": fones(cid),
                    "itens": x["itens"], "tk": tk, "ativo": True}
            hsh = assinatura(dict(novo, notaOk=link_google))
            if (cache.get("p:" + doc_id) or [None])[0] == hsh:
                continue      # nada mudou: não gasta gravação
            batch.set(col.document(doc_id), dict(novo, atualizadoEm=agora, notaOk=link_google), merge=True)
            cache["p:" + doc_id] = [hsh, True, novo["cel"] or "", cid]; cache_mudou = True
            # ficha da nota de satisfação (a cliente responde pelo link; o robô nunca mexe na nota)
            batch.set(col_notas.document(tk), {
                "data": data_iso, "pid": doc_id, "c": cid, "nm": nome, "n": primeiro,
                "p": sorted({i["prof"] for i in x["itens"] if i.get("prof")}),
                "s": sorted({i["servico"] for i in x["itens"] if i.get("servico")}),
                "g": link_google}, merge=True)
            ops += 2
            if ops >= 400:
                batch.commit(); batch, ops = db.batch(), 0
    batch.commit()
    log(f"Pós-atendimento: {total} clientes ({', '.join(datas)})")

    # cache: só os últimos 8 dias
    for k in [k for k in cache if k[2:12] < limite]:
        del cache[k]; cache_mudou = True
    if cache_mudou:
        cache_ref.set({"h": cache, "atualizadoEm": agora})
    # limpeza: listas com mais de 7 dias
    for nome_col in ("voox_confirmacoes", "voox_posatend") if "--rapido" not in sys.argv else ():
        velhos = list(db.collection(nome_col).where("data", "<", limite).limit(400).stream())
        if velhos:
            b = db.batch()
            for doc in velhos:
                b.delete(doc.reference)
            b.commit()


def modelo_sugestoes(conjuntos, min_clientes=25):
    """quem faz A também costuma fazer B: P(B | A) contada sobre as clientes (24 meses quando disponível)"""
    cnt, co = Counter(), defaultdict(Counter)
    for S in conjuntos:
        L = [x for x in S if x and not NAO_SUGERIR.search(sem_acento(x))][:25]
        for a in L:
            cnt[a] += 1
            for b in L:
                if a != b:
                    co[a][b] += 1
    populares = {x for x, n in cnt.items() if n >= min_clientes}
    return cnt, co, populares


def sugerir(S, cnt, co, populares, n=2):
    bases = {base_servico(x) for x in S}
    melhor = {}
    for a in S:
        if cnt.get(a, 0) < 25:
            continue
        for t, k in co[a].items():
            if t not in populares or t in S or k < 10 or base_servico(t) in bases:
                continue
            p = k / cnt[a]
            if p > melhor.get(t, (0, ""))[0]:
                melhor[t] = (p, a)
    top = sorted(melhor.items(), key=lambda x: -x[1][0])[:n]
    return [{"s": t, "p": round(p * 100), "a": a} for t, (p, a) in top if p >= 0.15]


def montar_oportunidades(d, sumidas, hist=None):
    """clientes frequentes (3+ serviços em 120 dias, vieram nos últimos 60): campanhas de tipos que nunca fizeram
    (olhando 24 meses quando o histórico está disponível) e sugestão do serviço que clientes parecidas fazem"""
    hist = hist or {}
    hoje = d["hoje"]
    por = defaultdict(lambda: {"nome": "", "datas": [], "serv": Counter()})
    for a in d["pagos"]:
        c = a.get("cliente")
        if not c or not a.get("dataHora"):
            continue
        x = por[str(c["id"])]
        x["nome"] = c.get("nome") or x["nome"]
        x["datas"].append(a["dataHora"][:10])
        x["serv"][limpa_serv((a.get("servico") or {}).get("nome"))] += 1
    todos = dict(hist)
    for cid, x in por.items():
        todos[cid] = set(todos.get(cid, set())) | set(x["serv"])
    cnt, co, populares = modelo_sugestoes(todos.values())
    out = {}
    for cid, x in por.items():
        n = len(x["datas"])
        if n < 3 or cid in sumidas or EH_CRIANCA.search(x["nome"]) or EXCLUIR_NOMES.search(x["nome"]):
            continue
        if (hoje - dt.date.fromisoformat(max(x["datas"]))).days > 60:
            continue
        S = todos[cid]
        servs = " | ".join(sem_acento(v) for v in S)
        alvo = [k for k, (_, faz, publico) in CAMPANHAS.items()
                if not re.search(faz, servs) and (publico is None or re.search(publico, servs))]
        sug = sugerir(S, cnt, co, populares)
        if not alvo and not sug:
            continue
        nome = limpa_nome(x["nome"])
        out[cid] = {"nome": nome, "primeiro": nome.split(" ")[0].capitalize() if nome else "", "n": n,
                    "ult": max(x["datas"]), "servicos": [k for k, _ in x["serv"].most_common(3)], "campanhas": alvo,
                    "sug": sug}
    log(f"Sugestões: modelo com {len(todos)} clientes e {len(populares)} serviços frequentes")
    return out


def retornos_campanhas(docs, d):
    """para cada mensagem enviada, procura se a cliente fez o serviço oferecido depois (até 90 dias)"""
    pagos = defaultdict(list)
    for a in d["pagos"]:
        c = a.get("cliente")
        if c and a.get("dataHora"):
            pagos[str(c["id"])].append(a)
    precos = d["precos"]
    novos = {}
    for cid, x in docs.items():
        env = x.get("enviados") or {}
        ret = dict(x.get("ret") or {})
        mudou = False
        for k, quando in env.items():
            if k in ret or not quando:
                continue
            ini = str(quando)[:10]
            fim = (dt.date.fromisoformat(ini) + dt.timedelta(days=90)).isoformat()
            if k == "sug":
                alvo = base_servico(x.get("sugEnviada") or "")
                ok = (lambda nome, alvo=alvo: alvo and base_servico(nome) == alvo)
            elif k in CAMPANHAS:
                faz = CAMPANHAS[k][1]
                ok = (lambda nome, faz=faz: re.search(faz, sem_acento(nome)))
            else:
                continue
            achou = [a for a in pagos.get(cid, []) if ini < a["dataHora"][:10] <= fim
                     and ok(limpa_serv((a.get("servico") or {}).get("nome")))]
            if achou:
                achou.sort(key=lambda a: a["dataHora"])
                ret[k] = {"d": achou[0]["dataHora"][:10], "s": limpa_serv((achou[0].get("servico") or {}).get("nome")),
                          "v": round(sum(precos.get(str((a.get("servico") or {}).get("id")), 0.0) for a in achou), 2)}
                mudou = True
        if mudou:
            novos[cid] = ret
    return novos


def ja_rodou_hoje(db, chave, hoje):
    """marca etapas pesadas que só precisam rodar uma vez por dia (economiza leituras do Firestore)"""
    ref = db.collection("voox_cache").document("dia")
    x = ref.get().to_dict() or {}
    if x.get(chave) == hoje.isoformat() and f"--{chave}" not in sys.argv:
        return True
    ref.set({chave: hoje.isoformat()}, merge=True)
    return False


def gravar_oportunidades(db, oport, fones, d=None):
    if d and ja_rodou_hoje(db, "oportunidades", d["hoje"]):
        log("Oportunidades: já atualizadas hoje")
        return
    col = db.collection("voox_oportunidades")
    agora = dt.datetime.now(TZ).isoformat(timespec="minutes")
    todos_docs = {doc.id: (doc.to_dict() or {}) for doc in col.select(["ativo", "enviados", "ret", "sugEnviada", "temEnv"]).stream()}
    existentes = {k for k, v in todos_docs.items() if v.get("ativo")}
    batch, ops, gravadas = db.batch(), 0, 0
    # retorno das mensagens já enviadas (vale também para quem saiu da lista por já ter feito o serviço)
    if d:
        rets = retornos_campanhas({k: v for k, v in todos_docs.items() if v.get("enviados")}, d)
        for cid, ret in rets.items():
            batch.set(col.document(cid), {"ret": ret, "temRet": True, "temEnv": True}, merge=True)
            ops += 1
        for cid, v in todos_docs.items():
            if v.get("enviados") and not v.get("temEnv") and cid not in rets:
                batch.set(col.document(cid), {"temEnv": True}, merge=True)
                ops += 1
        if rets:
            log(f"Oportunidades: {len(rets)} cliente(s) fizeram o serviço oferecido depois da mensagem")
    for cid, o in oport.items():
        if ops >= 400:
            batch.commit(); batch, ops = db.batch(), 0
        cel = fones(cid, essencial=False)
        if not cel:
            continue
        batch.set(col.document(cid), dict(o, cel=cel, ativo=True, atualizadoEm=agora), merge=True)
        ops += 1; gravadas += 1
        if ops >= 400:
            batch.commit(); batch, ops = db.batch(), 0
    for cid in existentes - set(oport):
        batch.set(col.document(cid), {"ativo": False, "atualizadoEm": agora}, merge=True)
        ops += 1
        if ops >= 400:
            batch.commit(); batch, ops = db.batch(), 0
    batch.commit()
    por_camp = Counter(c for o in oport.values() for c in o["campanhas"])
    por_camp["sug"] = sum(1 for o in oport.values() if o.get("sug"))
    log(f"Oportunidades: {gravadas} clientes · " + ", ".join(f"{(CAMPANHAS.get(k) or ('Sugestão',))[0]} {v}" for k, v in por_camp.items()))


# ---------------------------------------------------------------- clientes (12 meses)

POR_PARTE = 400   # clientes por documento (cada um fica bem abaixo do limite de 1 MB, mesmo com 24 meses de visitas)
DIAS_CLI = 730    # histórico de visitas por cliente (24 meses) — o painel filtra por data em cima disso
VERSAO_CLI = 4    # sobe quando o formato muda; força refazer no mesmo dia


def gravar_clientes(z, db, d, resumo, celulares):
    hoje = d["hoje"]
    meta_ref = db.collection("voox_clientes").document("meta")
    meta = meta_ref.get()
    md = (meta.to_dict() or {}) if meta.exists else {}
    if md.get("data") == hoje.isoformat() and md.get("v") == VERSAO_CLI and "--clientes" not in sys.argv:
        log("Clientes: já atualizado hoje")
        return
    desde = hoje - dt.timedelta(days=DIAS_CLI)
    ags = z.agendamentos(desde, hoje, STATUS_PAGO,
                         "dataHora,cliente(id,nome),servico(id,nome),profissional(nomeAgenda)")
    precos = d["precos"]
    # por cliente e por dia: valor de tabela, serviço principal (o mais caro) e profissional dele
    por = defaultdict(lambda: {"nome": "", "todos": set(), "dias": defaultdict(lambda: {"v": 0.0, "top": -1.0, "s": "", "p": ""})})
    tabela_mes = defaultdict(float)
    for a in ags:
        c = a.get("cliente")
        if not c or not a.get("dataHora"):
            continue
        x = por[str(c["id"])]
        x["nome"] = c.get("nome") or x["nome"]
        dia = a["dataHora"][:10]
        preco = precos.get(str((a.get("servico") or {}).get("id")), 0.0)
        x["todos"].add(limpa_serv((a.get("servico") or {}).get("nome")) or "")
        v = x["dias"][dia]
        v["v"] += preco
        tabela_mes[dia[:7]] += preco
        if preco > v["top"]:
            v["top"] = preco
            v["s"] = limpa_serv((a.get("servico") or {}).get("nome")) or ""
            v["p"] = ((a.get("profissional") or {}).get("nomeAgenda") or "").strip()
    # ajuste mês a mês: o preço de tabela vira o faturamento real de serviços daquele mês
    fator_mes = {}
    for m, tab in tabela_mes.items():
        real = (resumo["meses"].get(m) or {}).get("servicos", 0)
        fator_mes[m] = (real / tab) if tab > 0 and real > 0 else 1.0
    serv_ix, prof_ix = {}, {}

    def ix(tab, nome):
        if nome not in tab:
            tab[nome] = len(tab)
        return tab[nome]

    corte12 = (hoje - dt.timedelta(days=365)).isoformat()
    lista = []
    for cid, x in por.items():
        if EXCLUIR_NOMES.search(x["nome"]):
            continue
        ds = sorted(x["dias"])
        vs, v12, q12, s12, p12, d12 = [], 0.0, 0, Counter(), Counter(), []
        for dia in ds:
            o = x["dias"][dia]
            val = o["v"] * fator_mes.get(dia[:7], 1.0)
            # visita compacta: AAMMDD,valor,serviço,profissional (índices nas listas do documento meta)
            vs.append(f"{dia[2:4]}{dia[5:7]}{dia[8:10]},{round(val)},{ix(serv_ix, o['s'])},{ix(prof_ix, o['p'])}")
            if dia >= corte12:
                v12 += val; q12 += 1; d12.append(dia)
                if o["s"]: s12[o["s"]] += 1
                if o["p"]: p12[o["p"]] += 1
        item = {"i": cid, "n": limpa_nome(x["nome"]), "u": ds[-1], "vs": vs,
                "sv": sorted(ix(serv_ix, t) for t in x["todos"] if t),
                # resumo dos últimos 12 meses (compatível com a versão anterior do painel)
                "q": q12, "v": round(v12, 2), "s": s12.most_common(1)[0][0] if s12 else "",
                "r": p12.most_common(1)[0][0] if p12 else ""}
        if d12:
            item["pr"] = d12[0]
            if q12 > 1:
                item["iv"] = round((dt.date.fromisoformat(d12[-1]) - dt.date.fromisoformat(d12[0])).days / (q12 - 1))
        if celulares.get(cid):
            item["c"] = celulares[cid]
        lista.append(item)
    lista.sort(key=lambda o: (-o["v"], -len(o["vs"])))
    partes = [lista[i:i + POR_PARTE] for i in range(0, len(lista), POR_PARTE)] or [[]]
    batch = db.batch()
    for i, parte in enumerate(partes):
        batch.set(db.collection("voox_clientes").document(f"p{i:02d}"), {"itens": parte})
    for i in range(len(partes), md.get("partes", 0)):
        batch.delete(db.collection("voox_clientes").document(f"p{i:02d}"))
    batch.set(meta_ref, {"data": hoje.isoformat(), "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes"),
                         "partes": len(partes), "total": len(lista), "v": VERSAO_CLI,
                         "sd": [n for n, _ in sorted(serv_ix.items(), key=lambda t: t[1])],
                         "pd": [n for n, _ in sorted(prof_ix.items(), key=lambda t: t[1])],
                         "desde": desde.isoformat()})
    batch.commit()
    log(f"Clientes: {len(lista)} clientes em 24 meses ({len(partes)} partes), {len(ags)} atendimentos")
    # índice leve (id|nome|celular) para a recepção buscar clientes em Pacotes e Indicações — sem valores
    idx = sorted(lista, key=lambda o: o["n"])
    db.collection("voox_cli_idx").document("lista").set({
        "c": [f"{o['i']}|{o['n']}|{o.get('c') or ''}" for o in idx],
        "s": sorted(n for n in serv_ix if n), "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes")})


# ---------------------------------------------------------------- histórico dia a dia

MESES_HIST = 25          # meses guardados dia a dia (12 + mesmo período do ano anterior + atual)
MESES_POR_RODADA = 5     # meses antigos preenchidos por execução; o resto vem nas próximas


VERSAO_DIAS = 2     # sobe quando o formato muda; meses gravados em versão antiga são refeitos


def _min(a):
    try:
        return int(a.get("duracao") or 0)
    except (TypeError, ValueError):
        return 0


def montar_mes(z, mes_ini, hoje, precos=None):
    precos = precos or {}
    fim = min(date_add_months(mes_ini, 1) - dt.timedelta(days=1), hoje)
    dias = {}
    d = mes_ini
    while d <= fim:
        r = z.resumo_vendas(d, d)
        dias[d.day] = {"fat": r["fat"], "serv": r["servicos"], "prod": r["produtos"], "pac": r["pacotes"],
                       "com": r["comissao"], "res": r["resultado"], "cmd": r["comandas"],
                       "at": 0, "on": 0, "canc": 0, "falt": 0, "cli": set(), "s": Counter(),
                       "h": [0] * 24, "_p": defaultdict(lambda: {"q": 0, "m": 0, "b": 0, "v": 0.0, "c": 0, "f": 0})}
        d += dt.timedelta(days=1)

    def prof(a):
        return ((a.get("profissional") or {}).get("nomeAgenda") or "—").strip()

    def dia_de(a):
        return dias.get(int((a.get("dataHora") or "0000-00-00")[8:10]))

    for a in z.agendamentos(mes_ini, fim, STATUS_PAGO,
                            "dataHora,duracao,agendamentoMobile,cliente(id),servico(id,nome),profissional(nomeAgenda)"):
        x = dia_de(a)
        if not x or not a.get("dataHora"):
            continue
        x["at"] += 1
        if a.get("agendamentoMobile"):
            x["on"] += 1
        if a.get("cliente"):
            x["cli"].add(str(a["cliente"].get("id")))
        x["s"][limpa_serv((a.get("servico") or {}).get("nome")) or "—"] += 1
        x["h"][int(a["dataHora"][11:13])] += 1
        p = x["_p"][prof(a)]
        p["q"] += 1
        p["m"] += _min(a)
        p["v"] += precos.get(str((a.get("servico") or {}).get("id")), 0.0)
    for a in z.agendamentos(mes_ini, fim, STATUS_PERDA, "dataHora,status,profissional(nomeAgenda)"):
        x = dia_de(a)
        if not x:
            continue
        k = "canc" if a.get("status") == "CANCELADO" else "falt"
        x[k] += 1
        x["_p"][prof(a)]["c" if k == "canc" else "f"] += 1
    for a in z.agendamentos(mes_ini, fim, "BLOQUEIO_AGENDA", "dataHora,duracao,profissional(nomeAgenda)"):
        x = dia_de(a)
        if x:
            x["_p"][prof(a)]["b"] += _min(a)

    saida = {}
    for dia, x in dias.items():
        x["cli"] = sorted(x["cli"])
        # listas de {n, ...}: nome pode ter "/" ou "." (ruim como chave) e o Firestore não aceita lista dentro de lista
        x["s"] = [{"n": k, "q": v} for k, v in x["s"].most_common()]
        # valor por profissional: preço de tabela, ajustado para somar o faturamento real de serviços do dia
        tabela = sum(p["v"] for p in x["_p"].values())
        fator = (x["serv"] / tabela) if tabela > 0 else 0
        x["p"] = sorted([{"n": n, "q": p["q"], "m": p["m"], "b": p["b"], "v": round(p["v"] * fator, 2),
                          "c": p["c"], "f": p["f"]} for n, p in x["_p"].items()], key=lambda o: -o["q"])
        del x["_p"]
        saida[str(dia).zfill(2)] = x
    return {"mes": mes_ini.strftime("%Y-%m"), "completo": fim < hoje, "v": VERSAO_DIAS,
            "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes"), "dias": saida}


def meses_a_atualizar(hoje, existentes):
    atual = hoje.replace(day=1)
    alvo = [atual]
    anterior = date_add_months(atual, -1)
    if hoje.day <= 7 or not existentes.get(anterior.strftime("%Y-%m")):
        alvo.append(anterior)          # no começo do mês o anterior ainda recebe ajustes
    faltando = []
    for i in range(1, MESES_HIST):
        m = date_add_months(atual, -i)
        if m in alvo:
            continue
        if not existentes.get(m.strftime("%Y-%m")):
            faltando.append(m)
    return alvo + faltando[:MESES_POR_RODADA]


def atualizar_diario(z, db, hoje, precos):
    col = db.collection("voox_dias")
    existentes = {}
    for d in col.select(["completo", "v"]).stream():
        x = d.to_dict() or {}
        existentes[d.id] = bool(x.get("completo")) and (x.get("v") or 1) >= VERSAO_DIAS
    meses = meses_a_atualizar(hoje, existentes)
    for m in meses:
        doc = montar_mes(z, m, hoje, precos)
        col.document(doc["mes"]).set(doc)
        log(f"Dia a dia: {doc['mes']} gravado ({len(doc['dias'])} dias)")
    faltam = sum(1 for i in range(1, MESES_HIST)
                 if not existentes.get(date_add_months(hoje.replace(day=1), -i).strftime("%Y-%m"))) - (len(meses) - 1)
    if faltam > 0:
        log(f"Dia a dia: faltam ~{faltam} meses antigos; entram nas próximas execuções")


# ---------------------------------------------------------------- serviços feitos (detalhe por atendimento)

VERSAO_SERV = 1


def montar_servicos_mes(z, mes_ini, hoje, precos, resumo):
    fim = min(date_add_months(mes_ini, 1) - dt.timedelta(days=1), hoje)
    ags = z.agendamentos(mes_ini, fim, STATUS_PAGO,
                         "dataHora,cliente(id,nome),servico(id,nome),profissional(nomeAgenda)")
    # agrupa por dia + cliente + profissional + serviço (q = quantas vezes o serviço foi feito)
    grupos = defaultdict(lambda: {"v": 0.0, "q": 0})
    tabela = 0.0
    for a in ags:
        if not a.get("dataHora"):
            continue
        c = a.get("cliente") or {}
        sv = a.get("servico") or {}
        nome_c = limpa_nome(c.get("nome") or "") or "(sem cliente)"
        k = (a["dataHora"][8:10], nome_c, ((a.get("profissional") or {}).get("nomeAgenda") or "—").strip(),
             limpa_serv(sv.get("nome")) or "—")
        preco = precos.get(str(sv.get("id")), 0.0)
        grupos[k]["v"] += preco
        grupos[k]["q"] += 1
        tabela += preco
    real = (resumo["meses"].get(mes_ini.strftime("%Y-%m")) or {}).get("servicos", 0)
    fator = (real / tabela) if tabela > 0 and real > 0 else 1.0
    sd, cd, pd = {}, {}, {}

    def ix(t, n):
        if n not in t:
            t[n] = len(t)
        return t[n]

    itens = []
    for (dia, cli, prof, serv), g in sorted(grupos.items()):
        # "DD,serviço,cliente,profissional,valor,quantidade" (índices nas listas sd/cd/pd)
        itens.append(f"{dia},{ix(sd, serv)},{ix(cd, cli)},{ix(pd, prof)},{round(g['v'] * fator, 2)},{g['q']}")

    def lista(t):
        return [n for n, _ in sorted(t.items(), key=lambda x: x[1])]

    return {"mes": mes_ini.strftime("%Y-%m"), "completo": fim < hoje, "v": VERSAO_SERV,
            "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes"),
            "sd": lista(sd), "cd": lista(cd), "pd": lista(pd), "it": itens, "fator": round(fator, 4)}


def gravar_servicos(z, db, hoje, precos, resumo):
    col = db.collection("voox_servicos")
    existentes = {}
    for doc in col.select(["completo", "v"]).stream():
        x = doc.to_dict() or {}
        existentes[doc.id] = bool(x.get("completo")) and (x.get("v") or 0) >= VERSAO_SERV
    for m in meses_a_atualizar(hoje, existentes):
        doc = montar_servicos_mes(z, m, hoje, precos, resumo)
        col.document(doc["mes"]).set(doc)
        log(f"Serviços: {doc['mes']} gravado ({len(doc['it'])} linhas, {len(doc['sd'])} serviços)")


# ---------------------------------------------------------------- horários vagos

GAP_MIN = 45            # buraco mínimo na agenda (minutos)
CANDS_POR_PROF = 12


def _hm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def montar_vagas(z, d, dia, fones, cands_antigas=None):
    hoje = d["hoje"]
    h = (d.get("horario") or [{}] * 7)[dia.weekday()] or {}
    abre, fecha = h.get("ini") or 8 * 60, h.get("fim") or 20 * 60
    if dia == hoje:
        agora = dt.datetime.now(TZ)
        abre = max(abre, agora.hour * 60 + agora.minute + 60)
    ags = z.agendamentos(dia, dia, STATUS_FUTURO + ",PAGO", "dataHora,duracao,profissional(nomeAgenda),cliente(id)")
    blq = z.agendamentos(dia, dia, "BLOQUEIO_AGENDA", "dataHora,duracao,profissional(nomeAgenda)")
    ocup = defaultdict(list)
    for a in ags + blq:
        if not a.get("dataHora"):
            continue
        p = ((a.get("profissional") or {}).get("nomeAgenda") or "").strip()
        if not p:
            continue
        ini = int(a["dataHora"][11:13]) * 60 + int(a["dataHora"][14:16])
        ocup[p].append((ini, ini + max(15, _min(a) or 30), "cliente" in a))
    # quem trabalha no dia = tem pelo menos um atendimento marcado
    trabalham = {p for p, xs in ocup.items() if any(c for _, _, c in xs)}
    # histórico (120 dias) por cliente: visitas, última vez, e com quem / o quê
    hist = defaultdict(lambda: {"dias": set(), "nome": "", "com": Counter(), "serv": defaultdict(Counter)})
    for a in d["pagos"]:
        c = a.get("cliente") or {}
        if not c.get("id") or not a.get("dataHora"):
            continue
        x = hist[str(c["id"])]
        x["nome"] = c.get("nome") or x["nome"]
        x["dias"].add(a["dataHora"][:10])
        p = ((a.get("profissional") or {}).get("nomeAgenda") or "").strip()
        if p:
            x["com"][p] += 1
            x["serv"][p][limpa_serv((a.get("servico") or {}).get("nome"))] += 1
    marcadas = {str((a.get("cliente") or {}).get("id")) for a in d["futuros"] if a.get("cliente")}
    profs = []
    for p in sorted(trabalham):
        xs = sorted(ocup[p])
        gaps, cur = [], abre
        for i, (a, b, _) in enumerate(xs):
            if a - cur >= GAP_MIN and cur < fecha:
                gaps.append({"i": _hm(cur), "f": _hm(min(a, fecha)), "min": min(a, fecha) - cur, "borda": i == 0})
            cur = max(cur, b)
        if fecha - cur >= GAP_MIN:
            gaps.append({"i": _hm(cur), "f": _hm(fecha), "min": fecha - cur, "borda": True})
        gaps = [g for g in gaps if g["min"] >= GAP_MIN]
        cands = []
        if gaps and cands_antigas is not None:
            lista = [c for c in cands_antigas.get(p, []) if str(c.get("id")) not in marcadas]
            profs.append({"p": p, "gaps": gaps, "cands": lista})
            continue
        if gaps:
            for cid, x in hist.items():
                if not x["com"].get(p) or cid in marcadas or EH_CRIANCA.search(x["nome"]) or EXCLUIR_NOMES.search(x["nome"]):
                    continue
                ds = sorted(x["dias"])
                ult = dt.date.fromisoformat(ds[-1])
                desde = (dia - ult).days
                iv = round((ult - dt.date.fromisoformat(ds[0])).days / (len(ds) - 1)) if len(ds) > 1 else None
                if desde < max(14, round(0.8 * iv) if iv else 21):
                    continue
                atraso = desde / iv if iv else 1.0
                cands.append((x["com"][p] * min(atraso, 3), cid, x, desde, iv))
            cands.sort(key=lambda t: -t[0])
        lista = []
        for _, cid, x, desde, iv in cands[:CANDS_POR_PROF * 2]:
            cel = fones(cid, essencial=False)
            if not cel:
                continue
            nome = limpa_nome(x["nome"])
            item = {"id": cid, "n": nome, "primeiro": nome.split(" ")[0].capitalize() if nome else "", "cel": cel,
                    "s": x["serv"][p].most_common(1)[0][0] if x["serv"][p] else "", "dias": desde, "vezes": x["com"][p]}
            if iv:
                item["iv"] = iv
            lista.append(item)
            if len(lista) >= CANDS_POR_PROF:
                break
        profs.append({"p": p, "gaps": gaps, "cands": lista})
    profs.sort(key=lambda x: -sum(g["min"] for g in x["gaps"]))
    return profs


def gravar_vagas(z, db, d, fones, rapido=False):
    hoje = d["hoje"]
    col = db.collection("voox_vagas")
    dias = [hoje] + proximos_dias_abertos(hoje, d.get("horario"))
    for dia in dias:
        h = (d.get("horario") or [{}] * 7)[dia.weekday()] or {}
        if h and not h.get("aberto", True):
            continue
        antigas = None
        if rapido:
            snap = col.document(dia.isoformat()).get()
            antigas = {pp.get("p"): pp.get("cands") or [] for pp in ((snap.to_dict() or {}).get("profs") or [])} if snap.exists else {}
        profs = montar_vagas(z, d, dia, fones, antigas)
        col.document(dia.isoformat()).set({"data": dia.isoformat(), "profs": profs,
                                           "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes")}, merge=True)
        log(f"Horários vagos {dia.strftime('%d/%m')}: {sum(1 for p in profs if p['gaps'])} profissionais com buraco, "
            f"{sum(len(p['cands']) for p in profs)} clientes sugeridas")
    for doc in col.where("data", "<", hoje.isoformat()).limit(50).stream():
        doc.reference.delete()


# ---------------------------------------------------------------- comissão de cada profissional por serviço (cadastro de Usuários do Zelo)

def _vinculos(z, inativos):
    lista, page = [], 1
    while page < 40:
        c = z.get("/api/usuarios/vinculos", {"apenasComAcessoSistema": "false", "apenasInativos": "true" if inativos else "false",
                                             "fields": "id,nomeAgenda,apelido,profissional,ativo", "page": page,
                                             "q": "", "rpp": 100})["content"]
        lista += c.get("resultList") or []
        if not c.get("more"):
            break
        page += 1
    return lista


def gravar_comissoes_zelo(z, db):
    usuarios = _vinculos(z, False)
    # Profissional marcada como inativa no Zelo, mas que ainda aparece nos serviços dos últimos 13 meses:
    # também precisa do cadastro de comissão (ex.: vínculo desligado e ela segue atendendo).
    ativos = {(u.get("nomeAgenda") or "").strip() for u in usuarios}
    recentes = set()
    for doc in db.collection("voox_servicos").select(["pd"]).stream():
        recentes.update(n.strip() for n in ((doc.to_dict() or {}).get("pd") or []))
    extras = [u for u in _vinculos(z, True)
              if u.get("profissional") and (u.get("nomeAgenda") or "").strip() in recentes
              and (u.get("nomeAgenda") or "").strip() not in ativos]
    if extras:
        log("Comissões do Zelo: inativas no Zelo mas com serviços recentes: " + ", ".join(u.get("nomeAgenda") or "" for u in extras))
    usuarios += extras
    profs, n_serv = {}, 0
    for u in usuarios:
        if not u.get("profissional"):
            continue
        d = (z.get(f"/api/usuarios/{u['id']}") or {}).get("content") or {}
        serv = {}
        for x in d.get("servicos") or []:
            nome = limpa_serv((x.get("servico") or {}).get("nome"))
            if not nome:
                continue
            item = {"id": str((x.get("servico") or {}).get("id") or "")}
            if x.get("valorFixoComissao") is not None:
                item["fixo"] = float(x["valorFixoComissao"])
            item["pct"] = float(x["percentualComissao"]) if x.get("percentualComissao") is not None else (None if "fixo" in item else 0.0)
            if x.get("possuiComissaoFormaPagamento"):
                item["formaPgto"] = True
            serv[nome] = item
            n_serv += 1
        chave = (u.get("nomeAgenda") or d.get("nome") or "").strip()
        if not chave:
            continue
        profs[chave] = {"id": str(u["id"]), "apelido": u.get("apelido") or "", "ativo": bool(u.get("ativo")),
                        "naoRecebe": bool(d.get("naoRecebeComissao")), "todos": bool(d.get("possuiTodosServicos")),
                        "serv": serv}
    db.collection("voox_fin_cfg").document("comissoes_zelo").set({
        "profs": profs, "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes")})
    log(f"Comissões do Zelo: {len(profs)} profissionais, {n_serv} serviços com % cadastrado")


# ---------------------------------------------------------------- base completa de clientes (varredura e duplicidades)

BASE_POR_PARTE = 4000


def gravar_bloqueio_equipe(z, db):
    """Quem trabalha na casa não recebe promoção: cliente com o mesmo celular de um usuário ativo do Zelo,
    ou com 'CASA VOOX' / 'CASA PAGA' no nome, entra em voox_optout (nunca tira ninguém de lá).
    Lê a base de clientes que o próprio robô guarda em voox_base. Não escreve nomes no log (o log é público)."""
    us, page = [], 1
    while page <= 10:
        c = z.get("/api/usuarios", {"page": page, "rpp": 100, "q": ""})["content"]
        us += c.get("resultList") or []
        if not c.get("more"):
            break
        page += 1
    fones = {re.sub(r"\D", "", str(u.get("telefone") or ""))[-8:] for u in us if u.get("ativo")}
    fones = {f for f in fones if len(f) == 8 and len(set(f)) > 2}
    ja = {d.id for d in db.collection("voox_optout").stream()}
    novos = {}
    for doc in db.collection("voox_base").stream():
        if doc.id == "meta":
            continue
        for linha in (doc.to_dict() or {}).get("c") or []:
            a = linha.split("|")
            if len(a) < 4 or not a[0] or a[0] in ja:
                continue
            nome = sem_acento(a[1]).upper()
            cel = re.sub(r"\D", "", a[3])[-8:]
            if (cel and cel in fones) or re.search(r"CASA\s*VOOX|CASA\s*PAGA", nome):
                novos[a[0]] = a[1]
    agora = dt.datetime.now(TZ).isoformat(timespec="seconds")
    for cid, nome in list(novos.items())[:200]:
        db.collection("voox_optout").document(cid).set(
            {"nome": nome, "em": agora, "por": "robô", "nm": "Equipe da casa (automático): não enviar promoções"})
    log(f"Equipe fora das promoções: {len(novos)} novo(s) bloqueio(s)")


def gravar_base_clientes(z, db, hoje):
    meta_ref = db.collection("voox_base").document("meta")
    md = meta_ref.get().to_dict() or {}
    # relê a base em toda rodada completa (6h, 12h, 18h), mas não mais que 1x a cada 3h
    try:
        ult = dt.datetime.fromisoformat(md.get("atualizadoEm") or "")
        if (dt.datetime.now(TZ) - ult).total_seconds() < 3 * 3600 and "--base" not in sys.argv:
            log("Base de clientes: lida há menos de 3h")
            return
    except ValueError:
        pass
    campos = ("id,nome,apelido,celular,telefoneFixo,email,dataNascimento,codigoInterno,clienteVip,"
              "clienteDesejaReceberAcaoMarketing,clienteComplemento(cpf,sexo)")
    todos, page = [], 1
    while page <= 80:
        c = z.get("/api/clientes", {"clienteOuProfissionais": "TODOS", "fields": campos, "page": page,
                                    "rpp": 1000, "tipoBuscaCodigo": "CT"})["content"]
        todos += c.get("resultList") or []
        if not c.get("more"):
            break
        page += 1

    def limpo(v):
        return re.sub(r"[|\r\n]+", " ", str(v or "")).strip()

    linhas = []
    for o in todos:
        comp = (o.get("clienteComplemento") or [{}])[0] or {}
        linhas.append("|".join([
            limpo(o.get("id")), limpo(o.get("nome")), limpo(o.get("apelido")),
            re.sub(r"\D", "", str(o.get("celular") or "")), re.sub(r"\D", "", str(o.get("telefoneFixo") or "")),
            limpo(o.get("email")).lower(), limpo(o.get("dataNascimento"))[:10],
            re.sub(r"\D", "", str(comp.get("cpf") or "")), limpo(comp.get("sexo"))[:1],
            "1" if o.get("clienteVip") else "", "1" if o.get("clienteDesejaReceberAcaoMarketing") else "",
            limpo(o.get("codigoInterno"))]))
    partes = [linhas[i:i + BASE_POR_PARTE] for i in range(0, len(linhas), BASE_POR_PARTE)] or [[]]
    batch = db.batch()
    for i, parte in enumerate(partes):
        batch.set(db.collection("voox_base").document(f"p{i:02d}"), {"c": parte})
    for i in range(len(partes), md.get("partes", 0)):
        batch.delete(db.collection("voox_base").document(f"p{i:02d}"))
    batch.set(meta_ref, {"data": hoje.isoformat(), "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes"),
                         "partes": len(partes), "total": len(linhas),
                         "campos": "id|nome|apelido|celular|fixo|email|nascimento|cpf|sexo|vip|marketing|codigo"})
    batch.commit()
    log(f"Base de clientes: {len(linhas)} cadastros ({len(partes)} partes)")


# ---------------------------------------------------------------- reativação (24 meses, lista compacta)

REATIV_POR_PARTE = 3000


# ---------------------------------------------------------------- clientes VIP (Ouro)

def gravar_vip(db, d, docs_cli):
    """VIP Ouro: as que mais gastaram nos últimos 12 meses (pct% das clientes ativas) e vieram pelo menos minVis vezes.
    Recalcula a lista no começo de cada mês; quem fica abaixo do corte 2 meses seguidos sai. A gestão inclui/tira à mão
    (voox_vip/ajustes). Grava voox_vip/lista (sem valores, a recepção lê) e voox_vip/estado (com o corte, só a gestão)."""
    hoje = d["hoje"]
    mes = hoje.strftime("%Y-%m")
    agora = dt.datetime.now(TZ).isoformat(timespec="minutes")
    meta = docs_cli.get("meta") or {}
    sd, pd = meta.get("sd") or [], meta.get("pd") or []
    if not sd:
        log("VIP: lista de clientes ainda não existe; fica para a próxima")
        return
    cfg = (db.collection("voox_config").document("vip").get().to_dict() or {})
    pct = float(cfg.get("pct") or 3)
    min_vis = int(cfg.get("minVis") or 6)
    est_ref = db.collection("voox_vip").document("estado")
    est = est_ref.get().to_dict() or {}
    aj = db.collection("voox_vip").document("ajustes").get().to_dict() or {}
    incl, excl = aj.get("incluir") or {}, aj.get("excluir") or {}
    # período apurado: os 12 meses FECHADOS antes do mês atual (no dia 1/dez: 1/dez do ano passado a 30/nov)
    ini_p = date_add_months(hoje.replace(day=1), -12)
    fim_p = hoje.replace(day=1) - dt.timedelta(days=1)
    corte12, fim12 = ini_p.isoformat(), fim_p.isoformat()
    cli = {}
    for k, dd in docs_cli.items():
        if k == "meta":
            continue
        for it in dd.get("itens") or []:
            cid = str(it.get("i") or "")
            if not cid:
                continue
            dias, serv, prof = [], Counter(), Counter()
            vp, qp = 0.0, set()
            for v in it.get("vs") or []:
                a = v.split(",")
                dia = f"20{a[0][0:2]}-{a[0][2:4]}-{a[0][4:6]}"
                dias.append(dia)
                if corte12 <= dia <= fim12:
                    qp.add(dia)
                    try:
                        vp += float(a[1])
                    except (IndexError, ValueError):
                        pass
                    try:
                        j = int(a[2]); serv[sd[j]] += 1 if 0 <= j < len(sd) and sd[j] else 0
                    except (IndexError, ValueError):
                        pass
                    try:
                        j = int(a[3]); prof[pd[j]] += 1 if 0 <= j < len(pd) and pd[j] else 0
                    except (IndexError, ValueError):
                        pass
            cli[cid] = {"n": it.get("n") or "", "v": round(vp, 2), "q": len(qp), "dias": sorted(set(dias)),
                        "iv": it.get("iv"), "c": it.get("c") or "",
                        "s": (serv.most_common(1)[0][0] if serv else it.get("s") or ""),
                        "p": (prof.most_common(1)[0][0] if prof else it.get("r") or "")}
    ativas = sorted((c["v"] for c in cli.values() if c["q"] >= 1), reverse=True)
    if not ativas:
        return
    pos = max(1, round(len(ativas) * pct / 100))
    corte = ativas[min(pos, len(ativas)) - 1]
    elegiveis = {cid for cid, c in cli.items() if c["v"] >= corte and c["q"] >= min_vis}
    membros = dict(est.get("membros") or {})
    entradas, saidas = list(est.get("entradas") or []), list(est.get("saidas") or [])
    if est.get("mes") != mes:
        primeira = not membros
        for cid in elegiveis:
            if cid not in membros:
                membros[cid] = {"desde": hoje.isoformat(), "abaixo": 0}
                if not primeira:
                    entradas.append({"ci": cid, "n": cli[cid]["n"], "mes": mes})
            else:
                membros[cid]["abaixo"] = 0
        for cid in list(membros):
            if cid in elegiveis:
                continue
            membros[cid]["abaixo"] = int(membros[cid].get("abaixo") or 0) + 1
            if membros[cid]["abaixo"] >= 2:
                saidas.append({"ci": cid, "n": (cli.get(cid) or {}).get("n", ""), "mes": mes})
                del membros[cid]
        # posição no ranking do mês (1 = quem mais gastou no período); fica fixa até o próximo dia 1
        for i, cid in enumerate(sorted(membros, key=lambda c: -(cli.get(c) or {}).get("v", 0))):
            membros[cid]["rk"] = i + 1
        lim = date_add_months(hoje.replace(day=1), -6).strftime("%Y-%m")
        entradas = [x for x in entradas if x["mes"] >= lim]
        saidas = [x for x in saidas if x["mes"] >= lim]
        est = {"mes": mes, "membros": membros, "entradas": entradas, "saidas": saidas, "corte": round(corte, 2),
               "periodo": [corte12, fim12],
               "ativas": len(ativas), "elegiveis": len(elegiveis), "pct": pct, "minVis": min_vis, "calculadoEm": agora}
        est_ref.set(est)
        log(f"VIP: {len(membros)} Ouro (corte R$ {corte:,.2f} de {corte12} a {fim12}, {len(ativas)} clientes ativas)")
    final = {cid: dict(m, auto=True) for cid, m in membros.items() if cid not in excl}
    for cid, x in incl.items():
        if cid not in excl and cid not in final:
            final[cid] = {"desde": (x.get("em") or agora)[:10], "auto": False}
    itens = []
    for cid, m in final.items():
        c = cli.get(cid) or {"n": (incl.get(cid) or {}).get("n", ""), "dias": [], "iv": None, "c": "", "s": "", "p": "", "q": 0}
        desde = m.get("desde") or hoje.isoformat()
        itens.append({"ci": cid, "n": limpa_nome(c["n"]), "cel": c.get("c") or "", "desde": desde, "auto": m.get("auto", True),
                      "ult": c["dias"][-1] if c["dias"] else "", "iv": c.get("iv") or 0, "q12": c.get("q") or 0,
                      "vis": sum(1 for x in c["dias"] if x >= desde), "s": c.get("s") or "", "p": c.get("p") or "",
                      "risco": int(m.get("abaixo") or 0), "rk": int(m.get("rk") or 0)})
    itens.sort(key=lambda o: (o["rk"] or 99999, o["n"]))
    novo = {"itens": itens, "mes": mes, "periodo": est.get("periodo") or [corte12, fim12], "entradas": [x for x in entradas if x["mes"] == mes],
            "saidas": [x for x in saidas if x["mes"] == mes], "atualizadoEm": agora}
    ref = db.collection("voox_vip").document("lista")
    velho = ref.get().to_dict() or {}
    if {k: v for k, v in velho.items() if k != "atualizadoEm"} != {k: v for k, v in novo.items() if k != "atualizadoEm"}:
        ref.set(novo)


def gravar_reativ_lista(db, d, docs_cli):
    """Clientes que vieram 2+ vezes nos últimos 24 meses e pararam (mesma regra de antes: 30 dias e 1,5x o intervalo
    habitual; sem horário marcado; quem só vem para evento fica fora). Grava em poucos documentos (sem valores),
    para a recepção filtrar por período no app. Linha: id|nome|primeiro|celular|ultima|visitas|serviço|intervalo|prioridade|primeira"""
    hoje = d["hoje"]
    sd = (docs_cli.get("meta") or {}).get("sd") or []
    if not sd:
        log("Reativação 24m: lista de clientes ainda não existe; fica para a próxima")
        return
    futuros = {str((f.get("cliente") or {}).get("id")) for f in d["futuros"] if f.get("cliente")}
    ult_recente = {}
    for a in d["pagos"]:
        c = a.get("cliente")
        if c and a.get("dataHora"):
            k = str(c["id"])
            ult_recente[k] = max(ult_recente.get(k, ""), a["dataHora"][:10])
    cel = {}
    try:
        for doc in db.collection("voox_base").stream():
            if doc.id == "meta":
                continue
            for t in (doc.to_dict() or {}).get("c") or []:
                a = t.split("|")
                if len(a) > 3 and a[3]:
                    cel[a[0]] = celular_br(a[3])
    except Exception as e:
        log(f"  celulares da base não carregaram: {e}")
    linhas = []
    for k, dd in docs_cli.items():
        if k == "meta":
            continue
        for it in dd.get("itens") or []:
            cid = str(it.get("i") or "")
            if not cid or cid in futuros or EXCLUIR_NOMES.search(it.get("n") or ""):
                continue
            dias, serv = [], Counter()
            for v in it.get("vs") or []:
                a = v.split(",")
                dias.append(f"20{a[0][0:2]}-{a[0][2:4]}-{a[0][4:6]}")
                try:
                    j = int(a[2])
                    if 0 <= j < len(sd) and sd[j]:
                        serv[sd[j]] += 1
                except (IndexError, ValueError):
                    pass
            dias = sorted(set(dias))
            n = len(dias)
            if n < 2:
                continue
            ult = max(dias[-1], ult_recente.get(cid, ""))
            principal = serv.most_common(1)[0][0] if serv else ""
            if principal and SERV_EVENTO.search(principal):
                continue
            span = (dt.date.fromisoformat(dias[-1]) - dt.date.fromisoformat(dias[0])).days
            intervalo = max(7, round(span / (n - 1)))
            sem = (hoje - dt.date.fromisoformat(ult)).days
            if sem < max(MIN_DIAS_SUMIDA, FATOR_INTERVALO * intervalo):
                continue
            fone = it.get("c") or cel.get(cid) or ""
            nome = limpa_nome(it.get("n") or "")
            prim = nome.split(" ")[0].capitalize() if nome else ""
            linhas.append("|".join(re.sub(r"[|\r\n]+", " ", str(x)) for x in
                                   [cid, nome, prim, fone, ult, n, principal, intervalo, 1 if n >= 3 else 2, dias[0]]))
    partes = [linhas[i:i + REATIV_POR_PARTE] for i in range(0, len(linhas), REATIV_POR_PARTE)] or [[]]
    meta_ref = db.collection("voox_reativ_lista").document("meta")
    m0 = meta_ref.get()
    antes = ((m0.to_dict() or {}).get("partes", 0)) if m0.exists else 0
    batch = db.batch()
    for i, parte in enumerate(partes):
        batch.set(db.collection("voox_reativ_lista").document(f"p{i:02d}"), {"c": parte})
    for i in range(len(partes), antes):
        batch.delete(db.collection("voox_reativ_lista").document(f"p{i:02d}"))
    batch.set(meta_ref, {"data": hoje.isoformat(), "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes"),
                         "partes": len(partes), "total": len(linhas),
                         "campos": "id|nome|primeiro|celular|ultima|visitas|servico|intervalo|prioridade|primeira"})
    batch.commit()
    log(f"Reativação 24m: {len(linhas)} clientes sumidas ({sum(1 for l in linhas if l.split('|')[3])} com celular)")


# ---------------------------------------------------------------- hora de voltar: retorno por ciclo de cada serviço

def gravar_retornos(db, d, fones):
    hoje = d["hoje"]
    por = defaultdict(lambda: defaultdict(list))     # cliente -> serviço base -> [(dia, nome, prof)]
    nomes = {}
    for a in d["pagos"]:
        c = a.get("cliente") or {}
        if not c.get("id") or not a.get("dataHora"):
            continue
        nome_s = limpa_serv((a.get("servico") or {}).get("nome"))
        if not nome_s or NAO_SUGERIR.search(sem_acento(nome_s)):
            continue
        cid = str(c["id"])
        nomes[cid] = c.get("nome") or nomes.get(cid, "")
        por[cid][base_servico(nome_s)].append((a["dataHora"][:10], nome_s, ((a.get("profissional") or {}).get("nomeAgenda") or "").strip()))
    # ciclo automático: mediana dos intervalos entre repetições do mesmo serviço pela mesma cliente
    inter = defaultdict(list)
    for cid, ss in por.items():
        for b, L in ss.items():
            ds = sorted({x[0] for x in L})
            for i in range(1, len(ds)):
                n = (dt.date.fromisoformat(ds[i]) - dt.date.fromisoformat(ds[i - 1])).days
                if 5 <= n <= 110:
                    inter[b].append(n)
    auto = {b: sorted(v)[len(v) // 2] for b, v in inter.items() if len(v) >= 10}
    manual = {}
    try:
        for x in ((db.collection("voox_config").document("ciclos").get().to_dict() or {}).get("itens") or []):
            manual[x.get("s")] = int(x.get("d") or 0)
    except Exception as e:
        log(f"Retorno: ciclos manuais não lidos ({e})")
    marcadas = {str((a.get("cliente") or {}).get("id")) for a in d["futuros"] if a.get("cliente")}
    itens, uso = [], Counter()
    for cid, ss in por.items():
        if cid in marcadas or EH_CRIANCA.search(nomes.get(cid, "")) or EXCLUIR_NOMES.search(nomes.get(cid, "")):
            continue
        for b, L in ss.items():
            ciclo = manual.get(b, auto.get(b))
            if not ciclo:
                continue
            L.sort()
            ult, nome_s, prof = L[-1]
            vence = dt.date.fromisoformat(ult) + dt.timedelta(days=ciclo)
            atraso = (hoje - vence).days
            if atraso < -21 or atraso > ciclo:      # até 3 semanas antes (para antecipar em semana fraca)
                continue
            uso[b] += 1
            itens.append({"ci": cid, "n": limpa_nome(nomes.get(cid, "")), "cel": fones(cid, essencial=False), "s": nome_s, "b": b,
                          "ult": ult, "ciclo": ciclo, "vence": vence.isoformat(), "p": prof, "q": len({x[0] for x in L})})
    itens.sort(key=lambda x: (x["vence"], -x["q"]))
    ciclos = sorted([{"s": b, "auto": auto.get(b, 0), "n": len(inter.get(b, [])), "lista": uso.get(b, 0)}
                     for b in set(auto) | set(manual)], key=lambda x: -x["n"])
    db.collection("voox_retorno").document("lista").set({"data": hoje.isoformat(), "itens": itens[:1500], "ciclos": ciclos,
                                                          "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes")})
    log(f"Hora de voltar: {len(itens)} clientes · {len(auto)} serviços com ciclo automático")


# ---------------------------------------------------------------- clientes de quem saiu (profissionais que deixaram a casa)

EXPROF_PADRAO = ["ITAMAR", "GISELE", "CARLIANA"]
AREAS_EX = [("dep", r"DEPIL|BUCO|VIRILHA|AXILA|CERA|LASER"), ("sob", r"SOBRANCELHA|CILIO|HENNA"),
            ("maq", r"MAQUIA"), ("unha", r"MANICURE|PEDICURE|UNHA|ESMALT|\bGEL\b|PODOLOG|ALONGAMENTO"),
            ("cab", r"CORTE|ESCOVA|COLORA|TINTURA|RAIZ|MECHA|LUZES|HIDRAT|PENTEADO|CABELO|PROGRESSIVA|BOTOX|CAUTERIZ|RECONSTR|TRATAMENTO CAPILAR")]


def area_ex(serv):
    s = sem_acento(serv or "").upper()
    for k, rx in AREAS_EX:
        if re.search(rx, s):
            return k
    return "out"


def gravar_ex_prof(db, d, fones):
    """Clientes de profissionais que saíram: quem foi atendida por ela 2+ vezes ou teve com ela o último atendimento
    antes da saída. A lista fica guardada (o histórico do robô é de 120 dias, então quem entra não sai mais);
    a cada rodada atualiza se a cliente já voltou (com quem) ou se tem horário marcado.
    Config: voox_config/exprof {itens:[{p:'ITAMAR', nova:'Vladimir ou Veri'}]} (a gestão edita no app).
    Grava voox_exprof/lista {profs:[{p, nome, saida, nova}], itens:[{ci,n,cel,x,s,q,ult,st,com,em}]} — sem valores."""
    hoje = d["hoje"]
    cfg_ref = db.collection("voox_config").document("exprof")
    cfg = cfg_ref.get().to_dict() or {}
    if not cfg.get("itens"):
        cfg = {"itens": [{"p": p, "nova": ""} for p in EXPROF_PADRAO]}
        cfg_ref.set(cfg, merge=True)
    chaves = [sem_acento(str(x.get("p") or "")).upper().strip() for x in cfg["itens"] if x.get("p")]
    if not chaves:
        log("Quem saiu: nenhuma profissional configurada")
        return
    ref = db.collection("voox_exprof").document("lista")
    antigo = ref.get().to_dict() or {}
    profs_ant = {x.get("p"): x for x in antigo.get("profs") or []}
    itens_ant = {(x.get("x"), x.get("ci")): x for x in antigo.get("itens") or []}

    def chave_de(nome_agenda):
        n = sem_acento(nome_agenda or "").upper().strip()
        for k in chaves:
            if n == k or n.startswith(k + " ") or n.startswith(k + "("):
                return k
        return None

    visitas = defaultdict(list)          # cliente -> [(dia, prof, chave_ex|None, serviço)]
    nomes, ult_ex, nome_ag = {}, {}, {}
    for a in d["pagos"]:
        c = a.get("cliente") or {}
        if not c.get("id") or not a.get("dataHora"):
            continue
        cid, dia = str(c["id"]), a["dataHora"][:10]
        pn = ((a.get("profissional") or {}).get("nomeAgenda") or "").strip()
        k = chave_de(pn)
        nomes[cid] = c.get("nome") or nomes.get(cid, "")
        visitas[cid].append((dia, pn, k, limpa_serv((a.get("servico") or {}).get("nome")) or ""))
        if k:
            ult_ex[k] = max(ult_ex.get(k, ""), dia)
            nome_ag[k] = pn
    profs = []
    for k in chaves:
        pa = profs_ant.get(k) or {}
        saida = max(ult_ex.get(k, ""), pa.get("saida", ""))
        nova = next((str(x.get("nova") or "") for x in cfg["itens"] if sem_acento(str(x.get("p") or "")).upper().strip() == k), "")
        profs.append({"p": k, "nome": nome_ag.get(k) or pa.get("nome") or k, "saida": saida, "nova": nova})
    saidas = {p["p"]: p["saida"] for p in profs}
    futuros = defaultdict(list)
    for f in d["futuros"]:
        c = f.get("cliente") or {}
        if c.get("id") and f.get("dataHora"):
            futuros[str(c["id"])].append((f["dataHora"][:10], ((f.get("profissional") or {}).get("nomeAgenda") or "").strip()))
    novos = {}
    for cid, L in visitas.items():
        if EH_CRIANCA.search(nomes.get(cid, "")) or EXCLUIR_NOMES.search(nomes.get(cid, "")):
            continue
        L.sort()
        for k in chaves:
            s = saidas.get(k)
            if not s:
                continue
            antes = [v for v in L if v[0] <= s]
            com_ex = [v for v in antes if v[2] == k]
            if not com_ex:
                continue
            dias_ex = sorted({v[0] for v in com_ex})
            if len(dias_ex) < 2 and antes[-1][2] != k:
                continue
            serv = Counter(v[3] for v in com_ex if v[3]).most_common(1)
            novos[(k, cid)] = {"ci": cid, "n": limpa_nome(nomes.get(cid, "")), "x": k, "s": serv[0][0] if serv else "",
                               "q": len(dias_ex), "ult": dias_ex[-1], "a": sorted({area_ex(v[3]) for v in com_ex})}
    itens = []
    for key in set(itens_ant) | set(novos):
        base = dict(itens_ant.get(key) or {})
        base.update(novos.get(key) or {})
        k, cid, s = base.get("x"), str(base.get("ci")), saidas.get(base.get("x"), "")
        if not k or not cid:
            continue
        areas = set(base.get("a") or [area_ex(base.get("s"))])
        depois = [v for v in visitas.get(cid, []) if v[0] > s and v[2] != k]
        mesmo = [v for v in depois if area_ex(v[3]) in areas]
        if mesmo:
            com = Counter(v[1] for v in mesmo).most_common(1)[0][0]
            base.update({"st": "voltou", "com": com, "em": mesmo[0][0]})
        elif base.get("st") == "voltou":
            pass
        elif futuros.get(cid):
            fut = sorted(futuros[cid])
            base.update({"st": "marcada", "com": fut[0][1], "em": fut[0][0]})
        elif depois:
            base.update({"st": "outro", "com": Counter(v[1] for v in depois).most_common(1)[0][0], "em": depois[0][0]})
        else:
            base.update({"st": "nao", "com": "", "em": ""})
        if not base.get("cel"):
            base["cel"] = fones(cid, essencial=False) or ""
        itens.append(base)
    itens.sort(key=lambda x: (x["x"], -int(x.get("q") or 0), x.get("n") or ""))
    ref.set({"profs": profs, "itens": itens[:4000], "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes")})
    resumo = ", ".join(f"{p['p']} {sum(1 for x in itens if x['x'] == p['p'])} ({sum(1 for x in itens if x['x'] == p['p'] and x['st'] == 'voltou')} voltaram)" for p in profs)
    log(f"Quem saiu: {resumo}")


# ---------------------------------------------------------------- combos do mês (listas para a tela "Envios de hoje")

def gravar_combos(db, d, docs_cli, fones):
    """Clientes de unha (veio pelo menos 1 vez nos últimos 6 meses e já fez unha aqui), sem horário marcado,
    separadas pelo que NÃO fizeram nos últimos 6 meses: cabelo (combo escova + mão) ou depilação
    (combo pé, mão e virilha). Quem fez cabelo/depilação há mais de 6 meses também entra.
    Grava voox_combo/lista {itens:[{ci,n,cel,a:['cab','dep'],q,ult}]} — sem valores; a recepção lê."""
    hoje = d["hoje"]
    meta = docs_cli.get("meta") or {}
    sd = meta.get("sd") or []
    if not sd:
        log("Combos: lista de clientes ainda não existe; fica para a próxima")
        return
    area_sd = [area_ex(s) for s in sd]
    futuros = {str((f.get("cliente") or {}).get("id")) for f in d["futuros"] if f.get("cliente")}
    lim6m = (hoje - dt.timedelta(days=183)).strftime("%y%m%d")
    itens = []
    for k, dd in docs_cli.items():
        if k == "meta":
            continue
        for it in dd.get("itens") or []:
            cid = str(it.get("i") or "")
            nome = it.get("n") or ""
            if not cid or cid in futuros or EH_CRIANCA.search(nome) or EXCLUIR_NOMES.search(nome):
                continue
            areas_sempre = {area_sd[j] for j in (it.get("sv") or []) if 0 <= j < len(area_sd)}
            recentes, areas_6m = [], set()
            for v in it.get("vs") or []:
                p = v.split(",")
                if v[:6] < lim6m:
                    continue
                recentes.append(v)
                if len(p) >= 3 and p[2].isdigit() and int(p[2]) < len(area_sd):
                    areas_6m.add(area_sd[int(p[2])])
            if not recentes or ("unha" not in areas_sempre and "unha" not in areas_6m):
                continue
            alvo = [a for a in ("cab", "dep") if a not in areas_6m]
            if not alvo:
                continue
            itens.append({"ci": cid, "n": nome, "cel": it.get("c") or "", "a": alvo, "q": len(recentes), "ult": it.get("u") or ""})
    itens.sort(key=lambda x: (x["q"], x["ult"]), reverse=True)
    for x in itens[:1500]:
        if not x["cel"]:
            x["cel"] = fones(x["ci"], essencial=False) or ""
    itens = [x for x in itens[:1500] if x["cel"]]
    db.collection("voox_combo").document("lista").set({"itens": itens, "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes")})
    log(f"Combos: {sum(1 for x in itens if 'cab' in x['a'])} sem cabelo · {sum(1 for x in itens if 'dep' in x['a'])} sem depilação")


# ---------------------------------------------------------------- previsão: valor da agenda à frente

def medias_por_servico(db, hoje, meses=3):
    """valor médio real de cada serviço (mesma base de Serviços feitos: tabela ajustada ao faturamento do mês)"""
    soma, qtd = defaultdict(float), defaultdict(int)
    for i in range(meses):
        m = date_add_months(hoje.replace(day=1), -i).strftime("%Y-%m")
        doc = db.collection("voox_servicos").document(m).get().to_dict() or {}
        sd = doc.get("sd") or []
        for t in doc.get("it") or []:
            a = t.split(",")
            if len(a) >= 6 and int(a[1]) < len(sd):
                soma[sd[int(a[1])]] += float(a[4]); qtd[sd[int(a[1])]] += int(a[5])
    return {s: round(soma[s] / qtd[s], 2) for s in soma if qtd[s] >= 3}


NAO_PROF = {"—", "CASA", ""}


def escala_habitual(db, hoje, semanas=8):
    """quem costuma trabalhar em cada dia da semana: atendeu em pelo menos metade desses dias nas últimas semanas"""
    ini = hoje - dt.timedelta(weeks=semanas)
    dias_sem, trab = Counter(), defaultdict(Counter)
    for m in {ini.strftime("%Y-%m"), date_add_months(ini.replace(day=1), 1).strftime("%Y-%m"), hoje.strftime("%Y-%m")}:
        doc = db.collection("voox_dias").document(m).get().to_dict() or {}
        for dd, x in (doc.get("dias") or {}).items():
            dia = dt.date.fromisoformat(f"{m}-{dd}")
            if not (ini <= dia < hoje) or not (x.get("at") or 0):
                continue
            wd = dia.weekday()
            dias_sem[wd] += 1
            for o in x.get("p") or []:
                if (o.get("q") or 0) > 0 and o.get("n") not in NAO_PROF:
                    trab[wd][o["n"]] += 1
    return {str(wd): sorted(p for p, n in trab[wd].items() if n >= max(1, dias_sem[wd] * 0.5)) for wd in range(7)}


SEMANAS_PASSADAS = 8


def montar_passado(z, d, medias, escala, horario):
    """Últimas semanas (até ontem): minutos atendidos (pagos) ÷ minutos disponíveis, no mesmo critério da previsão."""
    hoje = d["hoje"]
    ini = hoje - dt.timedelta(days=hoje.weekday()) - dt.timedelta(weeks=SEMANAS_PASSADAS)
    ontem = hoje - dt.timedelta(days=1)
    if ontem < ini:
        return {}
    precos = d.get("precos") or {}
    ags = z.agendamentos(ini, ontem, STATUS_PAGO, "dataHora,duracao,servico(id,nome),profissional(nomeAgenda)")
    blq = defaultdict(int)
    try:
        for a in z.agendamentos(ini, ontem, "BLOQUEIO_AGENDA", "dataHora,duracao,profissional(nomeAgenda)"):
            if a.get("dataHora"):
                blq[(a["dataHora"][:10], ((a.get("profissional") or {}).get("nomeAgenda") or "").strip())] += _min(a) or 30
    except Exception as e:
        log(f"Semanas passadas: bloqueios não lidos ({e})")
    dias = {}
    x = ini
    while x <= ontem:
        dias[x.isoformat()] = {"v": 0.0, "q": 0, "m": 0, "cap": 0, "p": defaultdict(lambda: [0.0, 0, 0, 0])}
        x += dt.timedelta(days=1)
    for a in ags:
        dia = (a.get("dataHora") or "")[:10]
        if dia not in dias:
            continue
        prof = ((a.get("profissional") or {}).get("nomeAgenda") or "—").strip()
        sv = a.get("servico") or {}
        v = medias.get(limpa_serv(sv.get("nome")))
        if v is None:
            v = precos.get(str(sv.get("id")), 0.0)
        mins = _min(a) or 30
        o, pp = dias[dia], dias[dia]["p"][prof]
        o["m"] += mins; o["v"] += v; o["q"] += 1
        pp[0] += v; pp[1] += 1; pp[2] += mins
    for dia, o in dias.items():
        wd = dt.date.fromisoformat(dia).weekday()
        h = horario[wd] or {}
        aberto = (h.get("min") or 0) if h.get("aberto", True) else 0
        quem = set(escala.get(str(wd)) or []) | {p for p, v in o["p"].items() if v[1]}
        for p in quem:
            if p in NAO_PROF:
                continue
            cap = max(0, aberto - blq.get((dia, p), 0))
            o["p"][p][3] = cap
            o["cap"] += cap
        o["v"] = round(o["v"], 2)
        o["p"] = {k: [round(v[0], 2), v[1], v[2], v[3]] for k, v in o["p"].items() if any(v)}
    return dias


def gravar_previsao(z, db, d, rapido=False):
    hoje = d["hoje"]
    ref = db.collection("voox_previsao").document("agenda")
    velho = ref.get().to_dict() or {}
    medias, escala = velho.get("medias") or {}, velho.get("escala") or {}
    if not rapido or not medias or not escala:
        try:
            medias = medias_por_servico(db, hoje) or medias
            escala = escala_habitual(db, hoje) or escala
        except Exception as e:
            log(f"Previsão: médias/escala não calculadas ({e})")
    precos = d.get("precos") or {}
    horario = d.get("horario") or [{}] * 7
    fim = hoje + dt.timedelta(days=30 if rapido else 150)
    # bloqueios de agenda (folgas, cursos, almoço) entram como horário indisponível
    blq = defaultdict(int)
    try:
        for a in z.agendamentos(hoje, min(fim, hoje + dt.timedelta(days=90)), "BLOQUEIO_AGENDA", "dataHora,duracao,profissional(nomeAgenda)"):
            if a.get("dataHora"):
                blq[(a["dataHora"][:10], ((a.get("profissional") or {}).get("nomeAgenda") or "").strip())] += _min(a) or 30
    except Exception as e:
        log(f"Previsão: bloqueios não lidos ({e})")
    dias = {}
    x = hoje
    while x <= fim:
        dias[x.isoformat()] = {"v": 0.0, "q": 0, "m": 0, "cap": 0, "p": defaultdict(lambda: [0.0, 0, 0, 0])}
        x += dt.timedelta(days=1)
    sem_valor = 0
    hoje_pagos = [a for a in (d.get("pagos") or []) if (a.get("dataHora") or "")[:10] == hoje.isoformat()]
    for a in list(d["futuros"]) + [dict(a, _pago=True) for a in hoje_pagos]:
        dia = (a.get("dataHora") or "")[:10]
        if dia not in dias:
            continue
        prof = ((a.get("profissional") or {}).get("nomeAgenda") or "—").strip()
        o, pp = dias[dia], dias[dia]["p"][prof]
        mins = _min(a) or 30
        o["m"] += mins; pp[2] += mins
        if a.get("_pago"):
            continue          # já está no faturamento: conta só para a ocupação
        sv = a.get("servico") or {}
        v = medias.get(limpa_serv(sv.get("nome")))
        if v is None:
            v = precos.get(str(sv.get("id")), 0.0)
            if not v:
                sem_valor += 1
        o["v"] += v; o["q"] += 1
        pp[0] += v; pp[1] += 1
    for dia, o in dias.items():
        wd = dt.date.fromisoformat(dia).weekday()
        h = horario[wd] or {}
        aberto = (h.get("min") or 0) if h.get("aberto", True) else 0
        quem = set(escala.get(str(wd)) or []) | {p for p, v in o["p"].items() if v[1] or v[2]}
        for p in quem:
            if p in NAO_PROF:
                continue
            cap = max(0, aberto - blq.get((dia, p), 0))
            o["p"][p][3] = cap
            o["cap"] += cap
        o["v"] = round(o["v"], 2)
        o["p"] = {k: [round(v[0], 2), v[1], v[2], v[3]] for k, v in o["p"].items() if any(v)}
    antigos = {k: v for k, v in (velho.get("dias") or {}).items() if k >= hoje.isoformat() and k not in dias}
    passado = velho.get("passado") or {}
    if not rapido or not passado:
        try:
            passado = montar_passado(z, d, medias, escala, horario) or passado
        except Exception as e:
            log(f"Semanas passadas: {e}")
    passado = {k: v for k, v in passado.items() if k < hoje.isoformat()}
    novo = {"dias": dict(antigos, **dias), "passado": passado, "medias": medias, "escala": escala, "semValor": sem_valor,
            "ate": max(list(dias) + list(antigos)), "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes")}
    # semanas à frente (sem valores): % preenchida e horas livres por profissional — para a recepção encher semana fraca
    try:
        seg = hoje - dt.timedelta(days=hoje.weekday())
        semanas = []
        for i in range(3):
            a, b = seg + dt.timedelta(weeks=i), seg + dt.timedelta(weeks=i, days=6)
            m = cap = 0; livres = defaultdict(int)
            for dd, o in novo["dias"].items():
                if max(a, hoje).isoformat() <= dd <= b.isoformat():
                    m += o.get("m", 0); cap += o.get("cap", 0)
                    for p_, v in (o.get("p") or {}).items():
                        if len(v) > 3 and v[3]:
                            livres[p_] += max(0, v[3] - v[2])
            semanas.append({"de": a.isoformat(), "ate": b.isoformat(), "oc": round(m / cap, 3) if cap else None,
                            "livresH": round(max(0, cap - m) / 60), "profs": {k: round(v / 60, 1) for k, v in livres.items() if v >= 60}})
        rs = db.collection("voox_retorno").document("semanas")
        if (rs.get().to_dict() or {}).get("semanas") != semanas:
            rs.set({"semanas": semanas, "atualizadoEm": novo["atualizadoEm"]})
    except Exception as e:
        log(f"Semanas à frente: {e}")
    if velho.get("dias") == novo["dias"] and velho.get("medias") == medias and velho.get("passado") == passado:
        return
    ref.set(novo)
    tot = sum(o["v"] for o in dias.values())
    log(f"Previsão da agenda: R$ {tot:,.2f} em {sum(o['q'] for o in dias.values())} atendimentos até {fim.isoformat()}")


# ---------------------------------------------------------------- agendamentos novos (para medir quem agendou depois da mensagem)

def gravar_agendamentos_novos(db, d):
    """O Zelo não informa quando o horário foi marcado. A cada rodada o robô compara a agenda com a anterior:
    horário que não existia antes = agendado agora. Grava em voox_conv/novos {c:{cliente:["quando-viu|dataHora"]}}."""
    hoje = d["hoje"]
    agora = dt.datetime.now(TZ).isoformat(timespec="minutes")
    chaves = {}
    for a in list(d.get("futuros") or []) + list(d.get("pagos") or []):
        c = (a.get("cliente") or {}).get("id")
        if not c or not a.get("dataHora"):
            continue
        k = f"{c}|{a['dataHora'][:16]}|{(a.get('servico') or {}).get('id') or ''}"
        chaves[k] = (str(c), a["dataHora"][:16])
    cache_ref = db.collection("voox_cache").document("agvistos")
    cache = cache_ref.get().to_dict() or {}
    vistos = set(cache.get("k") or [])
    conv_ref = db.collection("voox_conv").document("novos")
    conv = conv_ref.get().to_dict() or {}
    desde = conv.get("desde") or agora
    novos = {k: v for k, v in (conv.get("c") or {}).items()}
    primeira = not cache.get("k")
    n = 0
    agora_novos = {}
    for k, (c, quando) in chaves.items():
        if k in vistos:
            continue
        vistos.add(k)
        if primeira:
            continue
        novos.setdefault(c, []).append(f"{agora}|{quando}")
        agora_novos.setdefault(c, []).append(quando)
        n += 1
    # fila de espera: quem estava esperando e ganhou horário novo sai da fila como "agendou"
    if agora_novos:
        try:
            for doc in db.collection("voox_fila").where("st", "in", ["esperando", "chamada"]).stream():
                f = doc.to_dict() or {}
                c = str(f.get("ci") or "")
                if c in agora_novos:
                    doc.reference.set({"st": "agendou", "agendouEm": agora, "agPara": min(agora_novos[c]), "autoAg": True}, merge=True)
                    log(f"  fila de espera: {f.get('nome', c)} agendou")
        except Exception as e:
            log(f"  fila de espera não conferida: {e}")
    corte = (hoje - dt.timedelta(days=130)).isoformat()
    vistos = sorted(k for k in vistos if k.split("|")[1] >= corte)
    lim = (hoje - dt.timedelta(days=150)).isoformat()
    novos = {c: [x for x in v if x[:10] >= lim] for c, v in novos.items()}
    novos = {c: v for c, v in novos.items() if v}
    if vistos != sorted(cache.get("k") or []):
        cache_ref.set({"k": vistos, "atualizadoEm": agora})
    if primeira or n or novos != (conv.get("c") or {}):
        conv_ref.set({"c": novos, "desde": desde, "atualizadoEm": agora})
    if n:
        log(f"Agendamentos novos desde a última rodada: {n}")


# ---------------------------------------------------------------- agenda de hoje (tablet da pesquisa de satisfação)

def gravar_agenda_hoje(z, db, hoje):
    ags = z.agendamentos(hoje, hoje, STATUS_FUTURO + "," + STATUS_PAGO,
                         "dataHora,cliente(id,nome),servico(nome),profissional(nomeAgenda)")
    itens = sorted([{"h": a["dataHora"][11:16], "ci": str((a.get("cliente") or {}).get("id")),
                     "c": limpa_nome((a.get("cliente") or {}).get("nome") or ""),
                     "s": limpa_serv((a.get("servico") or {}).get("nome")),
                     "p": ((a.get("profissional") or {}).get("nomeAgenda") or "").strip()}
                    for a in ags if a.get("dataHora") and (a.get("cliente") or {}).get("id")
                    and not EXCLUIR_NOMES.search((a.get("cliente") or {}).get("nome") or "")],
                   key=lambda o: (o["h"], o["c"]))
    ref = db.collection("voox_hoje").document("agenda")
    velho = ref.get().to_dict() or {}
    if velho.get("data") == hoje.isoformat() and velho.get("itens") == itens:
        return
    ref.set({"data": hoje.isoformat(), "itens": itens, "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes")})
    log(f"Agenda de hoje (tablet): {len(itens)} atendimentos")


# ---------------------------------------------------------------- pacotes (sessões usadas) e indicações

def _nome_chave(n):
    return re.sub(r"\s+", " ", sem_acento(limpa_nome(n or ""))).strip()


def gravar_pacotes(db, pagos, ini_janela):
    """cada atendimento pago de um serviço do pacote, depois da compra, desconta uma sessão.
    Só recalcula dentro da janela de atendimentos lidos; o que ficou antes dela é mantido."""
    pacs = [(doc.id, doc.to_dict() or {}) for doc in db.collection("voox_pacotes").where("ativo", "==", True).stream()]
    if not pacs:
        return
    ini = ini_janela.isoformat()
    por_cli = defaultdict(list)
    for a in pagos:
        c = a.get("cliente") or {}
        if c.get("id") and a.get("dataHora"):
            por_cli[str(c["id"])].append(a)
    agora = dt.datetime.now(TZ).isoformat(timespec="minutes")
    n_mud = 0
    for pid, p in pacs:
        servs = {sem_acento(limpa_serv(x)) for x in (p.get("servs") or [])}
        desde, ate = (p.get("desde") or p.get("compra") or "9999"), (p.get("validade") or "9999-12-31")
        novos = []
        for a in por_cli.get(str(p.get("ci")), []):
            dia = a["dataHora"][:10]
            sv = limpa_serv((a.get("servico") or {}).get("nome"))
            if dia >= ini and desde <= dia <= ate and sem_acento(sv) in servs:
                novos.append({"d": dia, "h": a["dataHora"][11:16], "s": sv,
                              "p": ((a.get("profissional") or {}).get("nomeAgenda") or "").strip()})
        antigos = [x for x in (p.get("auto") or []) if (x.get("d") or "") < ini]
        auto = sorted(antigos + novos, key=lambda x: (x["d"], x.get("h") or "", x["s"]))
        if auto != (p.get("auto") or []):
            db.collection("voox_pacotes").document(pid).update({"auto": auto, "autoEm": agora})
            n_mud += 1
        elif not p.get("autoEm") or p.get("autoEm", "")[:10] != agora[:10]:
            db.collection("voox_pacotes").document(pid).update({"autoEm": agora})
    log(f"Pacotes: {len(pacs)} ativos, {n_mud} com sessão nova")


def gravar_indicacoes(db, pagos):
    """amiga indicada que foi atendida (pago no Zelo) depois do registro vira 'veio'"""
    pend = [(doc.id, doc.to_dict() or {}) for doc in db.collection("voox_indicacoes").where("st", "==", "aguardando").stream()]
    if not pend:
        return
    vis = []
    for a in pagos:
        c = a.get("cliente") or {}
        if c.get("id") and a.get("dataHora"):
            vis.append((a["dataHora"][:10], str(c["id"]), _nome_chave(c.get("nome"))))
    vis.sort()
    n = 0
    for iid, x in pend:
        alvo = _nome_chave(x.get("nome"))
        if not alvo:
            continue
        t = alvo.split(" ")
        desde = str(x.get("criadoEm") or "")[:10]
        for dia, cid, nm in vis:
            if dia < desde or cid == str(x.get("ici")):
                continue
            u = nm.split(" ")
            # mesmo nome, ou mesmo primeiro e último nome
            if nm == alvo or (len(t) >= 2 and len(u) >= 2 and t[0] == u[0] and t[-1] == u[-1]):
                db.collection("voox_indicacoes").document(iid).update(
                    {"st": "veio", "veioEm": dia, "veioCi": cid, "veioNome": nm, "stPor": "robô"})
                n += 1
                break
    log(f"Indicações: {len(pend)} aguardando, {n} vieram agora")


# ---------------------------------------------------------------- clientes faltosas (180 dias, uma vez por dia)

def gravar_faltosas(z, db, d, fones):
    hoje = d["hoje"]
    ref = db.collection("voox_faltosas").document("lista")
    snap = ref.get()
    if snap.exists and (snap.to_dict() or {}).get("data") == hoje.isoformat() and "--faltosas" not in sys.argv:
        log("Faltosas: já atualizado hoje")
        return
    ini = hoje - dt.timedelta(days=180)
    perdas = z.agendamentos(ini, hoje, "FALTOU,CANCELADO", "dataHora,status,cliente(id,nome),servico(nome)")
    pagos = z.agendamentos(ini, hoje, STATUS_PAGO, "dataHora,cliente(id)")
    por = defaultdict(lambda: {"nome": "", "f": set(), "cx": set(), "a": set(), "s": Counter()})
    for a in perdas:
        c = a.get("cliente") or {}
        if not c.get("id") or not a.get("dataHora"):
            continue
        x = por[str(c["id"])]
        x["nome"] = c.get("nome") or x["nome"]
        (x["f"] if a.get("status") == "FALTOU" else x["cx"]).add(a["dataHora"][:10])
        x["s"][limpa_serv((a.get("servico") or {}).get("nome"))] += 1
    for a in pagos:
        c = a.get("cliente") or {}
        if c.get("id") and str(c["id"]) in por and a.get("dataHora"):
            por[str(c["id"])]["a"].add(a["dataHora"][:10])
    prox = {}
    for a in d["futuros"]:
        c = a.get("cliente") or {}
        if c.get("id") and a.get("dataHora"):
            k = str(c["id"])
            if k not in prox or a["dataHora"] < prox[k]:
                prox[k] = a["dataHora"][:16]
    itens = []
    for cid, x in por.items():
        f, a = len(x["f"]), len(x["a"])
        if not f or EXCLUIR_NOMES.search(x["nome"]) or EH_CRIANCA.search(x["nome"]):
            continue
        taxa = f / (f + a)
        if f < 2 and taxa < 0.34:
            continue
        nome = limpa_nome(x["nome"])
        item = {"i": cid, "n": nome, "primeiro": nome.split(" ")[0].capitalize() if nome else "", "f": f, "cx": len(x["cx"]),
                "a": a, "uf": max(x["f"]), "s": x["s"].most_common(1)[0][0] if x["s"] else ""}
        if prox.get(cid):
            item["prox"] = prox[cid]
        itens.append(item)
    itens.sort(key=lambda o: (-o["f"], -(o["f"] / (o["f"] + o["a"]))))
    itens = itens[:400]
    for o in itens:
        o["c"] = fones(o["i"], essencial=bool(o.get("prox")))
    ref.set({"data": hoje.isoformat(), "atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes"), "itens": itens})
    log(f"Faltosas: {len(itens)} clientes · {sum(1 for o in itens if o.get('prox'))} com horário marcado")


# ---------------------------------------------------------------- painel de cada profissional (só para quem tem acesso)

def slug_prof(p):
    return re.sub(r"[^a-z0-9]+", "-", sem_acento(p).lower()).strip("-") or "prof"


def gravar_paineis_prof(z, db, d):
    acessos = {doc.id: (doc.to_dict() or {}) for doc in db.collection("voox_prof_acesso").stream()}
    profs = sorted({v.get("prof") for v in acessos.values() if v.get("prof")})
    if not profs:
        log("Painel das profissionais: nenhuma profissional com acesso cadastrado")
        return
    hoje = d["hoje"]
    m0 = hoje.strftime("%Y-%m")
    m1 = date_add_months(hoje.replace(day=1), -1).strftime("%Y-%m")
    serv = {}
    for m in (m0, m1):
        snap = db.collection("voox_servicos").document(m).get()
        serv[m] = snap.to_dict() if snap.exists else {}
    regras = ((db.collection("voox_fin_cfg").document("comissoes_zelo").get().to_dict() or {}).get("profs") or {})

    def comissao(p, s, v, q):
        r = regras.get(p)
        if not r:
            return None, ""
        if r.get("naoRecebe"):
            return 0.0, "não recebe"
        x = (r.get("serv") or {}).get(s)
        if not x:
            return None, ""
        if x.get("fixo") is not None:
            return float(x["fixo"]) * q, f"R$ {x['fixo']:.0f} fixo"
        pc = float(x.get("pct") or 0)
        return v * pc / 100, f"{pc:g}%"

    ags = z.agendamentos(hoje, hoje + dt.timedelta(days=7), STATUS_FUTURO,
                         "dataHora,duracao,cliente(id,nome),servico(nome),profissional(nomeAgenda)")
    anot = {}
    try:
        ids = sorted({str((a.get("cliente") or {}).get("id")) for a in ags if (a.get("cliente") or {}).get("id")})
        refs = [db.collection("voox_anotacoes").document(i) for i in ids]
        for k in range(0, len(refs), 200):
            for sn in db.get_all(refs[k:k + 200]):
                if sn.exists:
                    fx = [x.get("t") for x in ((sn.to_dict() or {}).get("itens") or []) if x.get("fixa") and x.get("t")]
                    if fx:
                        anot[sn.id] = " · ".join(fx)[:300]
    except Exception as e:
        log(f"Anotações para a agenda das profissionais: {e}")
    # o que já foi oferecido a cada cliente da agenda (últimos 120 dias)
    ofer = {}
    try:
        lim_of = (hoje - dt.timedelta(days=120)).isoformat()
        rot = {"aceitou": "aceitou", "pensar": "vai pensar", "recusou": "recusou", "sem_resposta": "sem resposta"}
        refs = [db.collection("voox_ofertas").document(i) for i in ids]
        for k in range(0, len(refs), 200):
            for sn in db.get_all(refs[k:k + 200]):
                if sn.exists:
                    its = sorted([x for x in ((sn.to_dict() or {}).get("itens") or []) if str(x.get("em") or "")[:10] >= lim_of],
                                 key=lambda x: str(x.get("em")), reverse=True)[:2]
                    if its:
                        ofer[sn.id] = " · ".join(f"{str(x.get('s') or '').lower()} {str(x.get('em'))[8:10]}/{str(x.get('em'))[5:7]} ({rot.get(x.get('res'), '')})" for x in its)[:240]
    except Exception as e:
        log(f"Ofertas para a agenda das profissionais: {e}")
    corte = (hoje - dt.timedelta(days=90)).isoformat()
    notas = [x for x in (y.to_dict() for y in db.collection("voox_notas").where("nota", ">=", 0).stream()) if (x.get("data") or "") >= corte]
    vagas = [x.to_dict() for x in db.collection("voox_vagas").where("data", ">=", hoje.isoformat()).stream()]
    agora = dt.datetime.now(TZ).isoformat(timespec="minutes")
    # metas do mês: realizado de todas (para o ranking) pela mesma base do painel
    metas = (((db.collection("voox_config").document("metas_prof").get().to_dict() or {}).get("m") or {}).get(m0) or {})
    real = defaultdict(float)
    sd0, pd0 = serv[m0].get("sd") or [], serv[m0].get("pd") or []
    for t in serv[m0].get("it") or []:
        a = t.split(",")
        if len(a) >= 6 and int(a[3]) < len(pd0):
            real[pd0[int(a[3])]] += float(a[4])
    pcts = sorted(((real.get(p, 0) / float(x["meta"]), p) for p, x in metas.items() if x.get("meta")), reverse=True)
    posicao = {p: i + 1 for i, (_, p) in enumerate(pcts)}
    restam = sum(1 for i in range(1, 32) if (hoje + dt.timedelta(days=i)).month == hoje.month
                 and (hoje + dt.timedelta(days=i)).weekday() != 6)
    for p in profs:
        meses = {}
        for m, doc in serv.items():
            sd, cd, pd = doc.get("sd") or [], doc.get("cd") or [], doc.get("pd") or []
            itens, tot = [], {"q": 0, "v": 0.0, "com": 0.0, "sem": 0}
            for t in doc.get("it") or []:
                a = t.split(",")
                if len(a) < 6 or int(a[3]) >= len(pd) or pd[int(a[3])] != p:
                    continue
                sv, v, q = sd[int(a[1])], float(a[4]), int(a[5])
                cm, regra = comissao(p, sv, v, q)
                itens.append({"d": f"{m}-{a[0]}", "c": cd[int(a[2])], "s": sv, "v": round(v, 2), "q": q,
                              "cm": round(cm, 2) if cm is not None else None, "r": regra})
                tot["q"] += q; tot["v"] += v
                if cm is None:
                    tot["sem"] += q
                else:
                    tot["com"] += cm
            tot["v"], tot["com"] = round(tot["v"], 2), round(tot["com"], 2)
            meses[m] = {"tot": tot, "itens": sorted(itens, key=lambda o: o["d"], reverse=True)}
        agenda = sorted([{"d": a["dataHora"][:10], "h": a["dataHora"][11:16], "c": limpa_nome((a.get("cliente") or {}).get("nome") or ""),
                          "s": limpa_serv((a.get("servico") or {}).get("nome")), "min": _min(a),
                          "ci": str((a.get("cliente") or {}).get("id") or ""),
                          **({"an": anot[str((a.get("cliente") or {}).get("id"))]} if anot.get(str((a.get("cliente") or {}).get("id"))) else {}),
                          **({"of": ofer[str((a.get("cliente") or {}).get("id"))]} if ofer.get(str((a.get("cliente") or {}).get("id"))) else {})}
                         for a in ags if ((a.get("profissional") or {}).get("nomeAgenda") or "").strip() == p and a.get("dataHora")],
                        key=lambda o: (o["d"], o["h"]))
        nts = sorted([{"d": x.get("data"), "nota": x.get("nota"), "com": x.get("comentario") or "", "s": x.get("s") or [], "n": x.get("n") or ""}
                      for x in notas if p in (x.get("p") or []) and x.get("nota") is not None], key=lambda o: o["d"], reverse=True)[:60]
        vg = []
        for v in vagas:
            for pp in v.get("profs") or []:
                if pp.get("p") == p and pp.get("gaps"):
                    vg.append({"data": v.get("data"), "gaps": pp["gaps"], "cands": pp.get("cands") or []})
        mt = metas.get(p) or {}
        meta = {"m": m0, "meta": float(mt.get("meta") or 0), "real": round(real.get(p, 0), 2), "bonus": float(mt.get("bonus") or 0),
                "superMeta": float(mt.get("superMeta") or 0), "bonusSuper": float(mt.get("bonusSuper") or 0),
                "pos": posicao.get(p, 0), "de": len(pcts), "restam": restam}
        db.collection("voox_prof").document(slug_prof(p)).set({
            "prof": p, "atualizadoEm": agora, "meses": meses, "agenda": agenda, "notas": nts,
            "vagas": sorted(vg, key=lambda o: o["data"]), "meta": meta})
    log(f"Painel das profissionais: {len(profs)} atualizado(s)")


# ---------------------------------------------------------------- modo rápido (a cada 15 min no horário de funcionamento)

# ---------------------------------------------------------------- resultado das campanhas (só o João vê)
CAMP_AREA = {"unha": r"MANICURE|PEDICURE|PODOLOG|UNHA|ESMALT|MAOS|PES\b|FRANCESINHA",
             "dep": r"DEPILA|SOBRANCELHA|BUCO|VIRILHA|AXILA|CILIO",
             }
COMBO_ITENS = {"c2": [("mão", r"MANICURE"), ("pé", r"PEDICURE"), ("virilha", r"VIRILHA")],
               "c1": [("escova", r"ESCOVA"), ("lavado", r"LAVADO"), ("mão", r"MANICURE")]}


def gravar_campanhas(z, db, hoje, precos=None):
    """Cruza quem recebeu mensagem (combos e clientes antigas) com os horários do Zelo a partir do dia do envio.
    Grava voox_campanhas/resumo (regra do Firestore: só o João lê). Nada de nome no log (o log do GitHub é público)."""
    # na rodada rápida (de 15 em 15 min) roda no máximo a cada 2h: a conta lê ~1.500 documentos do Firestore
    if "--rapido" in sys.argv and "--campanhas" not in sys.argv:
        ult = (db.collection("voox_campanhas").document("resumo").get().to_dict() or {}).get("atualizadoEm") or ""
        try:
            if (dt.datetime.now(TZ) - dt.datetime.fromisoformat(ult)).total_seconds() < 2 * 3600:
                log("Campanhas: atualizadas há menos de 2h")
                return
        except ValueError:
            pass
    def dia(x):
        return str(x or "")[:10]
    combo = {}
    for doc in db.collection("voox_combo_ctrl").stream():
        x = doc.to_dict() or {}
        if x.get("camp") in ("c1", "c2") and dia(x.get("em")):
            combo[doc.id] = {"camp": x["camp"], "env": dia(x.get("em"))}
    antiga = {}
    for doc in db.collection("voox_exprof_ctrl").stream():
        x = doc.to_dict() or {}
        if dia(x.get("chamadaEm")):
            antiga[doc.id] = {"env": dia(x.get("chamadaEm"))}
    reat = {}
    for doc in db.collection("voox_reativacao").where("enviadoEm", ">=", hoje.replace(day=1).isoformat()).stream():
        x = doc.to_dict() or {}
        if x.get("enviado") and dia(x.get("enviadoEm")):
            reat[doc.id] = {"env": dia(x.get("enviadoEm"))}
    ex_de = {}
    for it in (db.collection("voox_exprof").document("lista").get().to_dict() or {}).get("itens") or []:
        ex_de.setdefault(str(it.get("ci")), it.get("x") or "")
    cup = {"usados": 0, "ci": set()}
    for doc in db.collection("voox_cupons").where("camp", "==", "exprof").stream():
        x = doc.to_dict() or {}
        if x.get("usado"):
            cup["usados"] += 1
            cup["ci"].add(str(x.get("ci")))
    datas = [v["env"] for v in list(combo.values()) + list(antiga.values()) + list(reat.values())]
    ini = dt.date.fromisoformat(min(datas)) if datas else hoje.replace(day=1)
    ini = min(ini, hoje.replace(day=1))
    if precos is None:
        precos = z.catalogo()
    campos = "dataHora,status,cliente(id,nome),servico(id,nome),profissional(nomeAgenda)"
    ags = z.agendamentos(ini, hoje, STATUS_PAGO, campos) + z.agendamentos(hoje, hoje + dt.timedelta(days=75), STATUS_FUTURO, campos)
    por_cli, nomes = defaultdict(list), {}
    for a in ags:
        c = a.get("cliente") or {}
        if not c.get("id") or not a.get("dataHora"):
            continue
        cid = str(c["id"])
        nomes[cid] = limpa_nome(c.get("nome"))
        sid = str((a.get("servico") or {}).get("id") or "")
        por_cli[cid].append({"d": a["dataHora"][:10], "s": limpa_serv((a.get("servico") or {}).get("nome")), "v": float(precos.get(sid, 0.0)),
                             "p": re.sub(r"\s*\(.*$", "", (a.get("profissional") or {}).get("nomeAgenda") or "").strip().title(),
                             "pago": a.get("status") == STATUS_PAGO})

    def eh_combo(s):
        return "COMBO DEZ" in sem_acento(s).upper()

    def area(s):
        t = sem_acento(s).upper()
        for k, rx in CAMP_AREA.items():
            if re.search(rx, t):
                return k
        return "cab"

    def resumo_txt(lst):
        por_dia = defaultdict(list)
        for a in lst:
            por_dia[a["d"]].append(a)
        partes = []
        for d0 in sorted(por_dia)[:3]:
            L = por_dia[d0]
            sv = ", ".join(dict.fromkeys(a["s"].lower() for a in L))
            pr = ", ".join(dict.fromkeys(a["p"] for a in L if a["p"]))
            partes.append(f"{d0[8:10]}/{d0[5:7]}: {sv}" + (f" com {pr}" if pr else ""))
        return " · ".join(partes)

    def val(lst):
        return round(sum(a.get("v", 0.0) for a in lst), 2)

    def faltando(lst, camp):
        tem = " ".join(sem_acento(a["s"]).upper() for a in lst)
        return [n for n, rx in COMBO_ITENS[camp] if not re.search(rx, tem)]

    def qual_combo(lst):
        t = " ".join(sem_acento(a["s"]).upper() for a in lst)
        return "c1" if re.search(r"ESCOVA|LAVADO", t) else "c2"

    linhas = {k: {"rec": 0, "combo": 0, "outro": 0, "vieram": 0} for k in ("c1", "c2", "ex", "reat")}
    L, vistos_combo = [], set()
    for cid, info in combo.items():
        k = info["camp"]
        linhas[k]["rec"] += 1
        depois = [a for a in por_cli.get(cid, []) if a["d"] >= info["env"]]
        cmb = [a for a in depois if eh_combo(a["s"])]
        alvo = [a for a in depois if not eh_combo(a["s"]) and area(a["s"]) != "unha"]
        dias = defaultdict(list)
        for a in depois:
            dias[a["d"]].append(a)
        parecido = [lst for lst in dias.values() if not faltando(lst, k)] if not cmb else []
        if parecido:
            # marcou os 3 serviços do combo no mesmo dia, mas com preço normal
            lst = parecido[0]
            linhas[k]["outro"] += 1
            linhas[k]["vieram"] += any(a["pago"] for a in lst)
            L.append({"ci": cid, "n": nomes.get(cid, ""), "t": "outro", "camp": k, "env": info["env"], "txt": resumo_txt(lst) + " (preço normal)",
                      "at": f"Conferir: parece combo {k[1]}", "pago": all(a["pago"] for a in lst), "v": val(lst)})
            continue
        if not cmb and not alvo:
            continue
        if cmb:
            vistos_combo.add(cid)
            linhas[k]["combo"] += 1
            kk = qual_combo(cmb)
            falta = faltando([a for a in depois if a["d"] in {b["d"] for b in cmb}], kk)
            lc = cmb + [a for a in depois if a["d"] in {b["d"] for b in cmb} and a not in cmb]
            L.append({"ci": cid, "n": nomes.get(cid, ""), "t": "combo", "camp": k, "cb": kk, "env": info["env"], "txt": resumo_txt(lc),
                      "at": ("Combo incompleto: falta " + ", ".join(falta)) if falta else "", "pago": all(a["pago"] for a in cmb), "v": val(lc)})
        else:
            linhas[k]["outro"] += 1
            L.append({"ci": cid, "n": nomes.get(cid, ""), "t": "outro", "camp": k, "env": info["env"], "txt": resumo_txt(alvo),
                      "at": "", "pago": all(a["pago"] for a in alvo), "v": val(alvo)})
        linhas[k]["vieram"] += any(a["pago"] for a in (cmb or alvo))
    # quem marcou serviço COMBO DEZ sem ter recebido mensagem pela lista
    for cid, lst in por_cli.items():
        cmb = [a for a in lst if eh_combo(a["s"]) and a["d"] >= "2026-12-01"]
        if not cmb or cid in vistos_combo:
            continue
        kk = qual_combo(cmb)
        falta = faltando([a for a in lst if a["d"] in {b["d"] for b in cmb}], kk)
        lc = [a for a in lst if a["d"] in {b["d"] for b in cmb}]
        L.append({"ci": cid, "n": nomes.get(cid, ""), "t": "combo", "camp": "", "cb": kk, "env": "", "txt": resumo_txt(lc),
                  "at": ("Combo incompleto: falta " + ", ".join(falta)) if falta else "", "pago": all(a["pago"] for a in cmb), "v": val(lc)})
    for cid, info in antiga.items():
        linhas["ex"]["rec"] += 1
        depois = [a for a in por_cli.get(cid, []) if a["d"] >= info["env"]]
        if not depois:
            continue
        linhas["ex"]["outro"] += 1
        linhas["ex"]["vieram"] += any(a["pago"] for a in depois)
        L.append({"ci": cid, "n": nomes.get(cid, ""), "t": "antiga", "camp": "ex", "env": info["env"], "x": (ex_de.get(cid) or "").title(),
                  "txt": resumo_txt(depois), "at": "", "pago": any(a["pago"] for a in depois), "cup": cid in cup["ci"], "v": val(depois)})
    for cid, info in reat.items():
        linhas["reat"]["rec"] += 1
        depois = [a for a in por_cli.get(cid, []) if a["d"] >= info["env"]]
        if not depois:
            continue
        linhas["reat"]["outro"] += 1
        linhas["reat"]["vieram"] += any(a["pago"] for a in depois)
        L.append({"ci": cid, "n": nomes.get(cid, ""), "t": "reativ", "camp": "reat", "env": info["env"],
                  "txt": resumo_txt(depois), "at": "", "pago": any(a["pago"] for a in depois), "v": val(depois)})
    L.sort(key=lambda x: (0 if x["at"] else 1, {"combo": 0, "antiga": 1, "reativ": 2, "outro": 3}[x["t"]], x["n"]))
    combos_tot = sum(1 for x in L if x["t"] == "combo")
    doc = {"atualizadoEm": dt.datetime.now(TZ).isoformat(timespec="minutes"),
           "linhas": linhas, "L": L[:500],
           "k": {"combo": combos_tot, "c1": sum(1 for x in L if x["t"] == "combo" and x.get("cb") == "c1"),
                 "c2": sum(1 for x in L if x["t"] == "combo" and x.get("cb") == "c2"),
                 "outro": linhas["c1"]["outro"] + linhas["c2"]["outro"],
                 "antigas": linhas["ex"]["outro"], "antigasRec": linhas["ex"]["rec"], "cupUsados": cup["usados"],
                 "reativ": linhas["reat"]["outro"], "reativRec": linhas["reat"]["rec"]}}
    if DRY:
        log(f"Campanhas (dry): {doc['k']}")
        return
    db.collection("voox_campanhas").document("resumo").set(doc)
    log(f"Campanhas: {doc['k']['combo']} combo · {doc['k']['outro']} outro serviço · {doc['k']['antigas']} antigas")


def main_rapido():
    """só o que muda durante o dia: faturamento de hoje, confirmações, pós-atendimento e horários vagos"""
    user, pwd = os.environ.get("ZELO_USER"), os.environ.get("ZELO_PASS")
    if not user or not pwd:
        sys.exit("Faltam os secrets ZELO_USER / ZELO_PASS")
    z = Zelo(user, pwd)
    z.login()
    hoje = dt.datetime.now(TZ).date()
    d = {"hoje": hoje, "horario": z.horario(), "precos": z.catalogo()}
    d["pagos"] = z.agendamentos(hoje - dt.timedelta(days=5), hoje, STATUS_PAGO,
                                "dataHora,agendamentoMobile,cliente(id,nome),servico(id,nome),profissional(id,nomeAgenda)")
    d["futuros"] = z.agendamentos(hoje, hoje + dt.timedelta(days=30), STATUS_FUTURO,
                                  "dataHora,duracao,status,cliente(id),servico(id,nome),profissional(nomeAgenda)")
    if DRY:
        log(f"--rapido --dry-run: {len(d['pagos'])} atendimentos em 5 dias, {len(d['futuros'])} marcados em 30 dias")
        return
    db = firestore_client()
    agora = dt.datetime.now(TZ).isoformat(timespec="minutes")
    m0 = hoje.replace(day=1)
    # faturamento do mês atual (gráfico) e o dia de hoje (painel)
    try:
        db.collection("voox_painel").document("resumo").set({
            "atualizadoEm": agora, "hoje": hoje.isoformat(), "meses": {m0.strftime("%Y-%m"): z.resumo_vendas(m0, hoje)}}, merge=True)
        dia = montar_mes(z, hoje, hoje, d["precos"])
        db.collection("voox_dias").document(dia["mes"]).set({"dias": dia["dias"], "atualizadoEm": agora}, merge=True)
        log(f"Hoje: R$ {(dia['dias'].get(hoje.strftime('%d')) or {}).get('fat', 0):,.2f}")
    except Exception as e:
        log(f"Faturamento de hoje falhou: {e}")
    fones = Fones(z, {})
    Fones.LIMITE_NOVOS = 40
    for etapa, fn in (("Mensagens do dia", lambda: gravar_mensagens_do_dia(z, db, d, fones)),
                      ("Horários vagos", lambda: gravar_vagas(z, db, d, fones, rapido=True)),
                      ("Agenda de hoje", lambda: gravar_agenda_hoje(z, db, hoje)),
                      ("Previsão", lambda: gravar_previsao(z, db, d, rapido=True)),
                      ("Pacotes", lambda: gravar_pacotes(db, d["pagos"], hoje - dt.timedelta(days=5))),
                      ("Indicações", lambda: gravar_indicacoes(db, d["pagos"])),
                      ("Agendamentos novos", lambda: gravar_agendamentos_novos(db, d)),
                      ("Campanhas", lambda: gravar_campanhas(z, db, hoje, d.get("precos")))):
        try:
            fn()
        except Exception as e:
            log(f"{etapa} falhou: {e}")
    log(f"Rápido: fim em {(time.time() - INICIO):.0f}s · {fones.novos} telefones buscados")


# ---------------------------------------------------------------- main

INICIO = time.time()
LIMITE_MIN = 28     # depois disso as etapas extras ficam para a próxima rodada (o GitHub corta em 40)


def main():
    user, pwd = os.environ.get("ZELO_USER"), os.environ.get("ZELO_PASS")
    if not user or not pwd:
        sys.exit("Faltam os secrets ZELO_USER / ZELO_PASS")
    z = Zelo(user, pwd)
    z.login()
    d = coletar(z)
    resumo = montar_resumo(d)
    candidatas, ultima, futuros = montar_reativacao(d)
    m = resumo["meses"][d["hoje"].strftime("%Y-%m")]
    log(f"Mês atual: R$ {m['fat']:,.2f} · ticket R$ {m['ticket']:,.2f} · "
        f"{resumo['kpis30']['atendimentos']} atendimentos em 30d · {len(candidatas)} sumidas")
    if DRY:
        log("--dry-run: nada gravado no Firebase")
        print(json.dumps({"kpis30": resumo["kpis30"], "servicos90": resumo["servicos90"][:5],
                          "exemploSumida": next(iter(candidatas.values()), None)}, ensure_ascii=False, indent=2))
        mes = montar_mes(z, d["hoje"].replace(day=1), d["hoje"], d["precos"])
        oport = montar_oportunidades(d, set(candidatas))
        log(f"Oportunidades (teste): {len(oport)} clientes · "
            + ", ".join(f"{CAMPANHAS[k][0]} {v}" for k, v in Counter(c for o in oport.values() for c in o['campanhas']).items()))
        log(f"Próximos dias abertos para confirmação: {[x.isoformat() for x in proximos_dias_abertos(d['hoje'], d['horario'])]}")
        anv = z.aniversariantes()
        log(f"Aniversariantes da semana: {len(anv)} · com celular: {sum(1 for a in anv if a['cel'])}")
        hoje_d = mes["dias"].get(str(d["hoje"].day - 1).zfill(2)) or {}
        log(f"Dia a dia (teste do mês atual): {len(mes['dias'])} dias · ontem: R$ {hoje_d.get('fat', 0):,.2f}, "
            f"{hoje_d.get('at', 0)} atendimentos")
        return
    db = firestore_client()
    pagos_por_cli = defaultdict(list)
    for a in d["pagos"]:
        if a.get("cliente"):
            pagos_por_cli[str(a["cliente"].get("id"))].append(a)
    gravar(z, db, resumo, candidatas, ultima, futuros, pagos_por_cli, d["precos"])
    try:
        gravar_aniversariantes(z, db, d["hoje"])
    except Exception as e:
        log(f"Aniversariantes falharam (o resto foi gravado): {e}")
    # o dia a dia alimenta o Painel: roda logo, antes das etapas mais demoradas
    try:
        atualizar_diario(z, db, d["hoje"], d["precos"])
    except Exception as e:
        log(f"Dia a dia falhou (o resto segue): {e}")
    conhecidos = {doc.id: (doc.to_dict() or {}).get("cel") for doc in db.collection("voox_reativacao").select(["cel"]).stream()}
    # celulares já conhecidos da lista de clientes (evita buscar de novo no Zelo, que é a parte lenta)
    hist, docs_cli = {}, {}
    try:
        docs_cli = {doc.id: (doc.to_dict() or {}) for doc in db.collection("voox_clientes").stream()}
        sd = (docs_cli.get("meta") or {}).get("sd") or []
        for k, dd in docs_cli.items():
            if k == "meta":
                continue
            for it in dd.get("itens") or []:
                if it.get("c") and it.get("i") and not conhecidos.get(str(it["i"])):
                    conhecidos[str(it["i"])] = it["c"]
                if it.get("i") and it.get("sv"):
                    hist[str(it["i"])] = {sd[j] for j in it["sv"] if 0 <= j < len(sd)}
    except Exception as e:
        log(f"Celulares da lista de clientes não carregaram: {e}")
    fones = Fones(z, {k: v for k, v in conhecidos.items() if v})
    for etapa, fn in (("Mensagens do dia", lambda: gravar_mensagens_do_dia(z, db, d, fones)),
                      ("Agendamentos novos", lambda: gravar_agendamentos_novos(db, d)),
                      ("Oportunidades", lambda: gravar_oportunidades(db, montar_oportunidades(d, set(candidatas), hist), fones, d)),
                      ("Hora de voltar", lambda: gravar_retornos(db, d, fones)),
                      ("Reativação 24m", lambda: gravar_reativ_lista(db, d, docs_cli)),
                      ("Quem saiu", lambda: gravar_ex_prof(db, d, fones)),
                      ("Combos", lambda: gravar_combos(db, d, docs_cli, fones)),
                      ("Campanhas", lambda: gravar_campanhas(z, db, d["hoje"], d.get("precos"))),
                      ("VIP", lambda: gravar_vip(db, d, docs_cli)),
                      ("Clientes", lambda: gravar_clientes(z, db, d, resumo, {k: v for k, v in fones.c.items() if v})),
                      ("Serviços", lambda: gravar_servicos(z, db, d["hoje"], d["precos"], resumo)),
                      ("Horários vagos", lambda: gravar_vagas(z, db, d, fones)),
                      ("Comissões do Zelo", lambda: gravar_comissoes_zelo(z, db)),
                      ("Faltosas", lambda: gravar_faltosas(z, db, d, fones)),
                      ("Agenda de hoje", lambda: gravar_agenda_hoje(z, db, d["hoje"])),
                      ("Previsão", lambda: gravar_previsao(z, db, d)),
                      ("Base de clientes", lambda: gravar_base_clientes(z, db, d["hoje"])),
                      ("Equipe fora das promoções", lambda: gravar_bloqueio_equipe(z, db)),
                      ("Pacotes", lambda: gravar_pacotes(db, d["pagos"], d["hoje"] - dt.timedelta(days=JANELA_DIAS))),
                      ("Indicações", lambda: gravar_indicacoes(db, d["pagos"])),
                      ("Painel das profissionais", lambda: gravar_paineis_prof(z, db, d))):
        minutos = (time.time() - INICIO) / 60
        if minutos > LIMITE_MIN and etapa not in ("Mensagens do dia",):
            log(f"{etapa}: pulado para não estourar o tempo ({minutos:.0f} min); roda na próxima execução")
            continue
        t0 = time.time()
        try:
            fn()
        except Exception as e:
            log(f"{etapa} falhou (o resto foi gravado): {e}")
        log(f"  {etapa}: {time.time() - t0:.0f}s")
    log(f"Fim · {(time.time() - INICIO) / 60:.1f} min · {fones.novos} telefones buscados no Zelo")


# ---------------------------------------------------------------- API oficial do Zelo (chave de produção)

class ZeloAPI:
    """https://openapi.zelo.tec.br — autenticação: Authorization: Bearer <ZELO_API_TOKEN>"""
    BASE = "https://openapi.zelo.tec.br"

    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})

    def get(self, path, params=None):
        r = self.s.get(self.BASE + path, params=params or {}, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"{path} → HTTP {r.status_code}: {r.text[:200]}")
        return r.json()

    def paginas(self, path, params=None, size=100, limite=200):
        out, page = [], 0
        while page < limite:
            j = self.get(path, dict(params or {}, page=page, size=size))
            out.extend(j.get("content") or [])
            if not j.get("hasNext"):
                break
            page += 1
        return out


def api_teste():
    """Só lê pela API oficial e mostra no log o que veio (sem nomes nem telefones: o log do GitHub é público)."""
    tok = os.environ.get("ZELO_API_TOKEN")
    if not tok:
        sys.exit("Falta o secret ZELO_API_TOKEN no workflow")
    api = ZeloAPI(tok)
    hoje = dt.datetime.now(TZ).date()
    def etapa(nome, fn):
        t0 = time.time()
        try:
            log(f"{nome}: {fn()} ({time.time() - t0:.1f}s)")
        except Exception as e:
            log(f"{nome}: FALHOU — {e}")
    etapa("Profissionais ativas", lambda: len(api.paginas("/api/v1/professionals")))
    etapa("Serviços", lambda: len(api.paginas("/api/v1/services")))
    TODOS = "SCHEDULED,IN_PROGRESS,PAID,CANCELLED,CANCELLED_BY_CLIENT,NO_SHOW,AGENDA_BLOCK,WAITLIST,WAITLIST_SCHEDULED,WAITLIST_CANCELLED"
    def dia(d):
        L = api.paginas("/api/v1/appointments", {"date": d.isoformat(), "status": TODOS})
        st = Counter(a.get("status") for a in L)
        campos = sorted(set(k for a in L[:20] for k in a)) if L else []
        return f"{len(L)} itens · status {dict(st)} · campos {campos}"
    etapa(f"Agenda de hoje ({hoje})", lambda: dia(hoje))
    etapa(f"Agenda de ontem", lambda: dia(hoje - dt.timedelta(days=1)))
    etapa(f"Agenda de amanhã", lambda: dia(hoje + dt.timedelta(days=1)))
    etapa("Agenda de hoje sem filtro de status (o que a API manda por padrão)", lambda: f"{len(api.paginas('/api/v1/appointments', {'date': hoje.isoformat()}))} itens")
    def espera():
        tot = Counter()
        for i in range(0, 21):
            for a in api.paginas("/api/v1/appointments", {"date": (hoje + dt.timedelta(days=i)).isoformat(), "status": "WAITLIST,WAITLIST_SCHEDULED,WAITLIST_CANCELLED"}):
                tot[a.get("status")] += 1
        return f"próximos 21 dias: {dict(tot) or 'nenhuma cliente na fila de espera do Zelo'}"
    etapa("Fila de espera do Zelo", espera)
    def cliente():
        L = api.get("/api/v1/customers", {"page": 0, "size": 5}).get("content") or []
        return f"{len(L)} na 1ª página · campos {sorted(set(k for c in L for k in c))}"
    etapa("Clientes", cliente)
    log("Teste da API terminado — nada foi gravado.")


if __name__ == "__main__":
    if "--api-teste" in sys.argv:
        api_teste()
    elif "--rapido" in sys.argv:
        main_rapido()
    else:
        main()

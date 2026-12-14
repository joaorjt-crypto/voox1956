#!/usr/bin/env python3
"""
Envio pela API oficial do WhatsApp (Cloud API da Meta) para a Voox 1956.

O painel grava a fila em voox_wa_fila (status "pendente"). Este robô roda a
cada 10 minutos no GitHub Actions, envia cada item com o modelo aprovado
e marca o resultado no próprio documento.

Secrets (GitHub > Settings > Secrets and variables > Actions):
  FIREBASE_SA_VOOX  -> JSON da conta de serviço do projeto voox-1956 (já existe)
  WA_TOKEN          -> token permanente do usuário do sistema (Meta Business)
  WA_PHONE_ID       -> "Identificação do número de telefone" (Phone number ID)

Configuração no Firestore, voox_config/whatsapp (o painel grava):
  ativo      true/false   liga e desliga tudo
  limiteDia  número       máximo de mensagens enviadas por dia (padrão 250)
  modelos    {combo_c1:{nome, idioma}, combo_c2:{...}, exprof:{...}}

Os logs do GitHub Actions são públicos: aqui nunca se imprime nome nem telefone.
"""
import datetime as dt
import json
import os
import sys
import time
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("America/Sao_Paulo")
API_VER = os.environ.get("WA_API_VER") or "v23.0"
DRY = "--dry-run" in sys.argv

# códigos de erro da Meta
ERR_OPTOUT = {131050}                       # cliente apertou "Parar promoções"
ERR_PARAR_TUDO = {190, 131031, 131042, 368}   # token, conta bloqueada, pagamento, restrição
ERR_DEVAGAR = {4, 80007, 130429, 131048, 131056}       # limite de envio ou qualidade: tenta na próxima rodada


def log(*a):
    print(*a, flush=True)


def firestore_client():
    import firebase_admin
    from firebase_admin import credentials, firestore
    sa = json.loads(os.environ["FIREBASE_SA_VOOX"])
    firebase_admin.initialize_app(credentials.Certificate(sa))
    return firestore.client()


def enviar(token, phone_id, cel, modelo, idioma, params):
    corpo = {
        "messaging_product": "whatsapp",
        "to": "55" + cel,
        "type": "template",
        "template": {
            "name": modelo,
            "language": {"code": idioma or "pt_BR"},
        },
    }
    if params:
        corpo["template"]["components"] = [{
            "type": "body",
            "parameters": [{"type": "text", "text": str(p)[:200]} for p in params],
        }]
    r = requests.post(
        f"https://graph.facebook.com/{API_VER}/{phone_id}/messages",
        headers={"Authorization": f"Bearer {token}"},
        json=corpo, timeout=30)
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.ok and j.get("messages"):
        return j["messages"][0].get("id"), None, None
    e = j.get("error") or {}
    det = (e.get("error_data") or {}).get("details") or e.get("message") or f"HTTP {r.status_code}"
    return None, int(e.get("code") or 0), str(det)[:200]


def main():
    token, phone_id = os.environ.get("WA_TOKEN"), os.environ.get("WA_PHONE_ID")
    if not token or not phone_id:
        log("WA_TOKEN / WA_PHONE_ID ainda não configurados. Nada a fazer.")
        return
    from firebase_admin import firestore
    db = firestore_client()

    cfg = (db.collection("voox_config").document("whatsapp").get().to_dict()) or {}
    if not cfg.get("ativo"):
        log("Envio pela API desligado no painel (voox_config/whatsapp.ativo). Nada a fazer.")
        return
    modelos = cfg.get("modelos") or {}
    limite = int(cfg.get("limiteDia") or 250)

    agora = dt.datetime.now(TZ)
    hoje = agora.date().isoformat()
    if agora.hour < 8 or agora.hour >= 21:
        log("Fora do horário (8h às 21h). Nada a fazer.")
        return

    fila = db.collection("voox_wa_fila")
    enviados_hoje = len(list(fila.where("dia", "==", hoje).where("status", "==", "enviado").select([]).stream()))
    vaga = max(0, limite - enviados_hoje)
    pend = sorted(
        (d for d in fila.where("status", "==", "pendente").limit(1000).stream()),
        key=lambda d: (d.to_dict() or {}).get("criadoEm") or "")
    log(f"Pendentes: {len(pend)} · enviadas hoje: {enviados_hoje} de {limite}")
    if not pend or not vaga:
        return

    cont = {"enviado": 0, "erro": 0, "optout": 0}
    for doc in pend[:vaga]:
        it = doc.to_dict() or {}
        camp = it.get("camp") or ""
        m = modelos.get(camp) or {}
        cel = str(it.get("cel") or "")
        if not m.get("nome"):
            doc.reference.update({"status": "erro", "erro": f"sem modelo configurado para {camp}", "dia": hoje})
            cont["erro"] += 1
            continue
        if len(cel) != 11:
            doc.reference.update({"status": "erro", "erro": "celular inválido", "dia": hoje})
            cont["erro"] += 1
            continue
        if DRY:
            log(f"[dry-run] enviaria {camp}")
            continue
        msg_id, cod, det = enviar(token, phone_id, cel, m["nome"], m.get("idioma"), it.get("params") or [])
        quando = dt.datetime.now(TZ).isoformat(timespec="seconds")
        if msg_id:
            doc.reference.update({"status": "enviado", "msgId": msg_id, "enviadoEm": quando, "dia": hoje})
            cont["enviado"] += 1
        elif cod in ERR_OPTOUT:
            doc.reference.update({"status": "optout", "erro": "cliente parou as promoções", "dia": hoje})
            ci = str(it.get("ci") or "")
            if ci:
                db.collection("voox_optout").document(ci).set(
                    {"nome": it.get("nome") or "", "em": quando, "por": "whatsapp", "nm": "Parou promoções no WhatsApp"},
                    merge=True)
            cont["optout"] += 1
        elif cod in ERR_DEVAGAR:
            log(f"A Meta pediu para ir mais devagar (código {cod}). Continua na próxima rodada.")
            break
        elif cod in ERR_PARAR_TUDO:
            log(f"Erro na conta do WhatsApp (código {cod}): {det}. Envio interrompido.")
            db.collection("voox_config").document("whatsapp").set(
                {"ultimoErro": {"codigo": cod, "detalhe": det, "em": quando}}, merge=True)
            break
        else:
            doc.reference.update({"status": "erro", "erro": f"{cod}: {det}", "dia": hoje})
            cont["erro"] += 1
        time.sleep(0.3)

    db.collection("voox_config").document("whatsapp").set(
        {"ultimaRodada": {"em": dt.datetime.now(TZ).isoformat(timespec="minutes"), **cont}}, merge=True)
    log(f"Rodada: {cont['enviado']} enviadas, {cont['erro']} com erro, {cont['optout']} pararam as promoções.")


if __name__ == "__main__":
    main()

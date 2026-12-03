# -*- coding: utf-8 -*-
"""Motor do Grafo de Fluxo de Agentes (Explore Chain) para o Painel de Agentes.

Combina automaticamente:
  1. Demanda & Spec do projeto (docs/spec.md + título do Kanban)
  2. Backlog e delegações (.kanban/board.json)
  3. Estado ao vivo dos terminais (agentes, atividades, falas, avisos e pendências)
  4. PRs/entregas detectadas
  5. Eventos explícitos em `.agents/flow.jsonl` (pensamentos, descobertas, provas)

Zero dependências externas (apenas Python Standard Library).
"""
import hashlib
import json
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path


TIPOS_NO = {
    "start": {"label": "Demanda", "cor": "#94a3b8", "icone": "flag", "ordem": 0},
    "target": {"label": "Plano / Spec", "cor": "#10b981", "icone": "target", "ordem": 1},
    "intent": {"label": "Delegação", "cor": "#38bdf8", "icone": "intent", "ordem": 2},
    "fact": {"label": "Fato / Ação", "cor": "#f59e0b", "icone": "fact", "ordem": 3},
    "gate": {"label": "Gate / Alerta", "cor": "#ef4444", "icone": "gate", "ordem": 4},
    "tip": {"label": "Decisão / Nota", "cor": "#a855f7", "icone": "tip", "ordem": 3},
    "proof": {"label": "Entrega / Prova", "cor": "#22c55e", "icone": "proof", "ordem": 5},
}

TIPOS_ARESTA = {
    "derive": {"label": "Derive", "cor": "#10b981", "tracejado": False},
    "intent_chain": {"label": "Delegação", "cor": "#60a5fa", "tracejado": True},
    "output": {"label": "Output", "cor": "#f59e0b", "tracejado": False},
    "gate": {"label": "Gate", "cor": "#f87171", "tracejado": True},
    "proof": {"label": "Proof", "cor": "#4ade80", "tracejado": False},
    "tip": {"label": "Nota", "cor": "#c084fc", "tracejado": True},
}

PRIORIDADE_TAG = {
    "alta": "P9",
    "urgente": "P10",
    "critica": "P10",
    "media": "P7",
    "normal": "P6",
    "baixa": "P4",
}


def _ler_resumo_spec(projeto_dir: Path):
    """Extrai título e primeiro parágrafo útil de docs/spec.md se existir."""
    spec_path = projeto_dir / "docs" / "spec.md"
    if not spec_path.exists():
        return None
    try:
        texto = spec_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None

    linhas = [l.strip() for l in texto.splitlines()]
    titulo = ""
    resumo_partes = []
    secoes = []
    for linha in linhas:
        if not linha:
            continue
        if linha.startswith("# ") and not titulo:
            titulo = linha[2:].strip()
            continue
        if linha.startswith("## "):
            secoes.append(linha[3:].strip())
            continue
        if not linha.startswith("#") and not linha.startswith("|") and not linha.startswith("```"):
            limpa = re.sub(r"[`*_>#]", "", linha).strip()
            if len(limpa) > 12 and len(resumo_partes) < 3:
                resumo_partes.append(limpa)

    return {
        "titulo": titulo or f"Spec · {projeto_dir.name}",
        "resumo": " ".join(resumo_partes)[:280] or "Especificação ativa do projeto em docs/spec.md.",
        "secoes": secoes[:8],
        "caminho": "docs/spec.md",
    }


def _normalizar_nome_agente(nome: str) -> str:
    if not nome:
        return ""
    s = re.sub(r"[^a-z0-9]+", "", nome.lower())
    if "minerva" in s or "orquestr" in s:
        return "minerva"
    if "back" in s or "api" in s:
        return "backend"
    if "front" in s or "ui" in s:
        return "frontend"
    if "qa" in s or "test" in s:
        return "qa"
    if "review" in s or "revis" in s:
        return "reviewer"
    return s


def _status_coluna_kanban(col_id: str) -> str:
    c = (col_id or "").lower()
    if "conclu" in c or "done" in c or "fim" in c:
        return "completed"
    if "progres" in c or "revis" in c or "doing" in c or "wip" in c:
        return "in_progress"
    if "bloq" in c or "block" in c:
        return "blocked"
    return "pending"


def _carregar_eventos_jsonl(projeto_dir: Path):
    """Lê eventos explícitos de `.agents/flow.jsonl` (um JSON por linha)."""
    caminho = projeto_dir / ".agents" / "flow.jsonl"
    if not caminho.exists():
        return []
    eventos = []
    try:
        for linha in caminho.read_text(encoding="utf-8", errors="ignore").splitlines():
            linha = linha.strip()
            if not linha:
                continue
            try:
                obj = json.loads(linha)
                if isinstance(obj, dict):
                    eventos.append(obj)
            except Exception:
                continue
    except Exception:
        return []
    return eventos[-120:]


def registrar_evento_fluxo(projeto_dir: Path, payload: dict):
    """Persiste um evento estruturado em `.agents/flow.jsonl`."""
    pasta = projeto_dir / ".agents"
    pasta.mkdir(parents=True, exist_ok=True)
    caminho = pasta / "flow.jsonl"

    tipo = str(payload.get("type") or payload.get("tipo") or "fact").lower()
    if tipo not in TIPOS_NO:
        tipo = "fact"

    edge_type = str(payload.get("edge_type") or payload.get("tipo_aresta") or "output").lower()
    if edge_type not in TIPOS_ARESTA:
        edge_type = "output"

    evento = {
        "id": str(payload.get("id") or f"evt-{int(time.time() * 1000)}"),
        "type": tipo,
        "title": str(payload.get("title") or payload.get("titulo") or "Evento do Fluxo")[:140],
        "summary": str(payload.get("summary") or payload.get("resumo") or "")[:400],
        "details": str(payload.get("details") or payload.get("detalhes") or ""),
        "status": str(payload.get("status") or "in_progress").lower(),
        "priority": str(payload.get("priority") or payload.get("prioridade") or ""),
        "agent": str(payload.get("agent") or payload.get("agente") or "Minerva"),
        "model": str(payload.get("model") or payload.get("modelo") or ""),
        "parents": payload.get("parents") if isinstance(payload.get("parents"), list) else [],
        "edge_type": edge_type,
        "edge_label": str(payload.get("edge_label") or TIPOS_ARESTA[edge_type]["label"]),
        "timestamp": payload.get("timestamp") or datetime.now().isoformat(),
    }

    with caminho.open("a", encoding="utf-8") as f:
        f.write(json.dumps(evento, ensure_ascii=False) + "\n")

    return evento


RE_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
RE_THOUGHT = re.compile(r"^[○●•]\s*Thought(?:\s+for\s+([0-9.]+[smh]))?\s*(?:\((.+?)\))?", re.IGNORECASE)
RE_TOOL_AGY = re.compile(r"^[●○⏺]\s*(Ran|Running|Edited|Editing|Explored|Exploring|Scheduled|Scheduling|Read|Reading|Wrote|Writing|Created|Updated|Checked|Searching)\b(.*)$", re.IGNORECASE)
RE_EXITED_ERR = re.compile(r"^[•●○]\s*Exited\s*\(status\s+([1-9]\d*)\)\s*(.*)$", re.IGNORECASE)
RE_WORKING = re.compile(r"^[•●○⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]\s*(Working|Thinking|Running command\.\.\.|Scheduling\.\.\.)\s*(.*)$", re.IGNORECASE)
RE_TASK_ID = re.compile(r"\b([A-Z]{2,5}-\d{1,4})\b")
RE_MAESTRI_ASK = re.compile(r'maestri\s+(?:ask|recruit|check)\s+"?([A-Za-z0-9_\- &]+?)"?(?:\s|$)', re.IGNORECASE)
RE_SUFIXO_UI = re.compile(r"\s*\(ctrl\+[ot]\s+to\s+expand\)\s*$", re.IGNORECASE)
RE_RUIDO_TELA = re.compile(
    r"(?:^[─━═]{8,}|^>\s*$|^›\s*Ask\s|^←\s*for\s+agents|^└\s*Tip:|5h\s+[▰▱█░]|monthly limit.*resets|Update available:|See full release notes|https://github\.com/openai/codex|^❯\s*$)",
    re.IGNORECASE,
)


def _limpar_linha_tela(linha: str) -> str:
    txt = RE_ANSI.sub("", linha or "").strip()
    txt = RE_SUFIXO_UI.sub("", txt).strip()
    txt = re.sub(r"\s+", " ", txt)
    return txt


def _extrair_passos_terminal(nome_agente: str, texto_tela: str, ag_info: dict = None):
    """Extrai pensamentos, comandos, delegações, bloqueios e entregas diretamente da tela viva do terminal."""
    if not texto_tela:
        return []

    try:
        import leitor as _leitor
        mascarar = _leitor.mascarar
    except Exception:
        mascarar = lambda s: s

    ag_info = ag_info or {}
    ag_chave = _normalizar_nome_agente(nome_agente)
    estado_vivo = ag_info.get("estado") or "ocioso"

    linhas_brutas = [_limpar_linha_tela(l) for l in texto_tela.splitlines()]
    linhas = [l for l in linhas_brutas if l and not RE_RUIDO_TELA.search(l)]
    if not linhas:
        return []

    passos = []
    vistos = set()

    def empurrar(tipo, titulo, resumo, status="completed", edge_type="output", prioridade="", alvo_delegado=""):
        resumo_limpo = mascarar(resumo).strip()
        titulo_limpo = mascarar(titulo).strip()
        chave_dedup = (tipo, titulo_limpo[:48].lower(), resumo_limpo[:48].lower())
        if chave_dedup in vistos:
            return
        vistos.add(chave_dedup)
        passos.append({
            "type": tipo,
            "title": titulo_limpo[:95],
            "summary": resumo_limpo[:210],
            "details": resumo_limpo,
            "status": status,
            "edge_type": edge_type,
            "priority": prioridade,
            "alvo_delegado": alvo_delegado,
        })

    # Percorre a janela mais recente da tela (últimas 60 linhas úteis)
    janela = linhas[-60:]
    for idx, linha in enumerate(janela):
        # Junta continuação imediata se a próxima linha for continuação de parágrafo
        bloco = linha
        if idx + 1 < len(janela):
            prox = janela[idx + 1]
            if not re.match(r"^[○●•⏺⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷⚠└├│\d]", prox) and len(bloco) < 180:
                bloco = bloco + " " + prox

        # 1. Pensamento explícito (Antigravity / Claude)
        m_th = RE_THOUGHT.match(linha)
        if m_th:
            dur = m_th.group(1) or ""
            conteudo = (m_th.group(2) or linha).strip().rstrip("….")
            empurrar(
                "tip",
                f"Pensamento{f' ({dur})' if dur else ''}",
                conteudo,
                status="completed",
                edge_type="tip",
            )
            continue

        # 2. Erro de execução / bloqueio
        m_err = RE_EXITED_ERR.match(linha)
        if m_err:
            code = m_err.group(1)
            cmd = (m_err.group(2) or "comando").strip()
            det = bloco
            for j in range(idx + 1, min(idx + 5, len(janela))):
                if any(k in janela[j].lower() for k in ("error", "failed", "caused by", "could not", "bloquead")):
                    det += "\n" + janela[j]
            empurrar(
                "gate",
                f"Falha (exit {code}) · {cmd[:48]}",
                det,
                status="blocked",
                edge_type="gate",
                prioridade="P9",
            )
            continue

        # 3. Ações de ferramenta (Ran, Edited, Scheduled, Explored)
        m_tool = RE_TOOL_AGY.match(linha)
        if m_tool:
            verbo = m_tool.group(1)
            resto = (m_tool.group(2) or "").strip()
            m_ask = RE_MAESTRI_ASK.search(resto)
            if m_ask and "ask" in resto.lower():
                alvo = m_ask.group(1).strip()
                empurrar(
                    "intent",
                    f"Delegação → {alvo}",
                    resto,
                    status="in_progress" if estado_vivo == "trabalhando" else "completed",
                    edge_type="intent_chain",
                    prioridade="P7",
                    alvo_delegado=_normalizar_nome_agente(alvo),
                )
            elif verbo.lower().startswith("schedul"):
                empurrar(
                    "tip",
                    "Monitoramento agendado",
                    resto,
                    status="in_progress",
                    edge_type="tip",
                )
            else:
                empurrar(
                    "fact",
                    f"{verbo} {resto[:52]}".strip(),
                    bloco,
                    status="completed",
                    edge_type="output",
                )
            continue

        # 4. Atividade em execução no momento
        m_work = RE_WORKING.match(linha)
        if m_work:
            empurrar(
                "fact",
                f"{nome_agente} · Executando agora",
                bloco,
                status="in_progress",
                edge_type="output",
            )
            continue

        # 5. Bloqueio explícito narrado pelo agente
        low = linha.lower()
        if any(k in low for k in ("ficou bloqueada", "bloqueado", "aguardando aprovação", "would you like to make")):
            empurrar(
                "gate",
                f"Bloqueio / Confirmação · {nome_agente}",
                bloco,
                status="blocked",
                edge_type="gate",
                prioridade="P9",
            )
            continue

        # 6. Conclusão / Aprovação / Verificação (Proof)
        if any(k in low for k in ("concluída", "concluido", "aprovado", "parecer final", "sintaxe javascript validada", "contract verified", "verificação")):
            m_tid = RE_TASK_ID.search(bloco)
            tid_tag = f"{m_tid.group(1)} · " if m_tid else ""
            empurrar(
                "proof",
                f"{tid_tag}Entrega / Verificação ({nome_agente})",
                bloco,
                status="completed",
                edge_type="proof",
            )
            continue

        # 7. Delegação narrada pela Minerva ("Aprovação enviada ao Back-End...")
        if ag_chave == "minerva" and any(k in low for k in ("aprovação enviada ao", "despachad", "aguardando a conclusão de")):
            alvo_det = ""
            for cand in ("back-end", "front-end", "test-qa", "reviewer"):
                if cand in low:
                    alvo_det = _normalizar_nome_agente(cand)
                    break
            m_tid = RE_TASK_ID.search(bloco)
            tid_tag = f"{m_tid.group(1)} · " if m_tid else ""
            empurrar(
                "intent",
                f"{tid_tag}Despacho → {alvo_det or 'Time'}",
                bloco,
                status="in_progress",
                edge_type="intent_chain",
                prioridade="P7",
                alvo_delegado=alvo_det,
            )
            continue

        # 8. Resumo / progresso substantivo em bullet (Codex `• A implementação...`)
        if linha.startswith("• ") and len(linha) > 35:
            m_tid = RE_TASK_ID.search(bloco)
            tid_tag = f"{m_tid.group(1)} · " if m_tid else ""
            empurrar(
                "fact",
                f"{tid_tag}{nome_agente} · Progresso",
                bloco[2:].strip(),
                status="in_progress" if estado_vivo == "trabalhando" else "completed",
                edge_type="output",
            )

    # Limita aos 4 passos mais recentes e relevantes por terminal para manter o grafo limpo
    if len(passos) > 4:
        passos = passos[-4:]

    # Se o agente está trabalhando e o último passo ficou 'completed', marca como 'in_progress'
    if passos and estado_vivo == "trabalhando" and passos[-1]["status"] == "completed" and passos[-1]["type"] != "proof":
        passos[-1]["status"] = "in_progress"

    return passos


RE_PROMPT_USER = re.compile(r"^[>❯]\s+(.+)$")
PALAVRAS_CONTINUACAO = (
    "ok", "sim", "nao", "não", "pode", "continua", "continuar", "aprovo", "aprovado",
    "volta a acompanhar", "terminou", "finalizou", "como esta", "como está", "status",
    "faz isso", "segue", "bora", "vai", "recarrega", "atualiza", "confirma", "beleza", "valeu",
)
PREFIXOS_NOVA_DEMANDA = (
    "proxima demanda", "próxima demanda", "nova demanda", "/nova", "novo fluxo",
)


def _hash_curto(texto: str) -> str:
    return hashlib.sha1((texto or "").encode("utf-8", errors="ignore")).hexdigest()[:8]


def _extrair_ultimo_prompt_usuario(texto_tela: str) -> str:
    """Extrai a última mensagem digitada pelo usuário no terminal da Minerva (`> ...`)."""
    if not texto_tela:
        return ""
    ultimo = ""
    for linha in texto_tela.splitlines():
        limpa = _limpar_linha_tela(linha)
        m = RE_PROMPT_USER.match(limpa)
        if m:
            cand = m.group(1).strip()
            if len(cand) >= 2 and not cand.startswith("/"):
                ultimo = cand
    return ultimo[:200]


def _eh_followup_curto(prompt_novo: str) -> bool:
    """Retorna True apenas para confirmações/acompanhamentos curtos que continuam o fluxo atual."""
    if not prompt_novo:
        return True
    p_low = prompt_novo.lower().strip()
    if any(p_low.startswith(pref) for pref in PREFIXOS_NOVA_DEMANDA):
        return False
    limpo = re.sub(r"[?!.,;:\s]+", " ", p_low).strip()
    if len(limpo) <= 28 and any(limpo == k or limpo.startswith(k + " ") or k in limpo for k in PALAVRAS_CONTINUACAO):
        return True
    return False


def _caminho_historico_fluxo(projeto_dir: Path) -> Path:
    return Path(projeto_dir).resolve() / ".agents" / "flow-history.json"


def _carregar_estado_historico(projeto_dir: Path) -> dict:
    caminho = _caminho_historico_fluxo(projeto_dir)
    if caminho.exists():
        try:
            data = json.loads(caminho.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict):
                data.setdefault("ativa", {})
                data.setdefault("arquivados", [])
                return data
        except Exception:
            pass
    return {"ativa": {}, "arquivados": []}


def _salvar_estado_historico(projeto_dir: Path, estado: dict):
    caminho = _caminho_historico_fluxo(projeto_dir)
    try:
        caminho.parent.mkdir(parents=True, exist_ok=True)
        # Mantém no máximo 25 fluxos arquivados para não crescer infinitamente
        estado["arquivados"] = (estado.get("arquivados") or [])[:25]
        caminho.write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def listar_sessoes_fluxo(projeto_dir: Path) -> list:
    """Retorna metadados da sessão ativa + histórico de fluxos arquivados."""
    estado = _carregar_estado_historico(projeto_dir)
    ativa = estado.get("ativa") or {}
    lista = [{
        "id": "live",
        "titulo": ativa.get("titulo") or "Fluxo Atual (Ao vivo)",
        "criado_em": ativa.get("criado_em") or datetime.now().isoformat(),
        "total_nos": ativa.get("total_nos") or 0,
        "ativo": True,
    }]
    for arq in (estado.get("arquivados") or []):
        lista.append({
            "id": arq.get("id"),
            "titulo": arq.get("titulo") or arq.get("id"),
            "criado_em": arq.get("criado_em") or "",
            "arquivado_em": arq.get("arquivado_em") or "",
            "total_nos": len((arq.get("snapshot") or {}).get("nodes") or []),
            "ativo": False,
        })
    return lista


def obter_fluxo_arquivado(projeto_dir: Path, session_id: str):
    """Retorna o snapshot congelado de um fluxo arquivado pelo ID."""
    estado = _carregar_estado_historico(projeto_dir)
    for arq in (estado.get("arquivados") or []):
        if str(arq.get("id")) == str(session_id):
            snap = dict(arq.get("snapshot") or {})
            snap["session_id"] = session_id
            snap["session_ativa"] = False
            snap["sessions"] = listar_sessoes_fluxo(projeto_dir)
            return snap
    return None


def arquivar_e_iniciar_novo_fluxo(projeto_dir: Path, titulo_novo: str = "", snapshot_atual: dict = None, prompt_gatilho: str = "", card_ids_vistos: list = None):
    """Arquiva o fluxo atual no histórico e inicia uma nova branch/sessão limpa com watermark."""
    estado = _carregar_estado_historico(projeto_dir)
    ativa = estado.get("ativa") or {}
    snap = snapshot_atual or ativa.get("ultimo_snapshot")

    if snap and len(snap.get("nodes") or []) >= 2:
        sid = ativa.get("id") or f"flow-{int(time.time())}"
        arquivado = {
            "id": sid,
            "titulo": ativa.get("titulo") or snap.get("nome") or "Fluxo anterior",
            "criado_em": ativa.get("criado_em") or datetime.now().isoformat(),
            "arquivado_em": datetime.now().isoformat(),
            "prompt": ativa.get("ultimo_prompt") or "",
            "passos_por_agente": ativa.get("passos_por_agente") or {},
            "snapshot": {
                "workspace": snap.get("workspace"),
                "nome": snap.get("nome"),
                "atualizadoEm": snap.get("atualizadoEm"),
                "layout": snap.get("layout"),
                "tipos_no": TIPOS_NO,
                "tipos_aresta": TIPOS_ARESTA,
                "nodes": snap.get("nodes") or [],
                "edges": snap.get("edges") or [],
                "stats": snap.get("stats") or {},
            },
        }
        estado["arquivados"] = [arquivado] + [a for a in (estado.get("arquivados") or []) if a.get("id") != sid]

    cards_para_ignorar = set(ativa.get("ignorar_card_ids") or [])
    for cid in (card_ids_vistos or ativa.get("card_ids_vistos") or []):
        if cid:
            cards_para_ignorar.add(str(cid))

    novo_id = f"flow-{int(time.time())}"
    estado["ativa"] = {
        "id": novo_id,
        "titulo": (titulo_novo or prompt_gatilho or "Novo Fluxo")[:90],
        "criado_em": datetime.now().isoformat(),
        "ultimo_prompt": prompt_gatilho or "",
        "ultimo_prompt_hash": _hash_curto(prompt_gatilho) if prompt_gatilho else "",
        "passos_por_agente": {},
        "ignorar_hashes": list(set(ativa.get("ignorar_hashes") or []) | set(ativa.get("hashes_vistos") or []))[-240:],
        "hashes_vistos": [],
        "ignorar_card_ids": list(cards_para_ignorar)[-120:],
        "card_ids_vistos": [],
        "total_nos": 0,
    }
    _salvar_estado_historico(projeto_dir, estado)
    return estado["ativa"]


def mesclar_com_anterior(projeto_dir: Path):
    """Desfaz o último corte: devolve os passos da sessão atual para o fluxo arquivado mais recente."""
    estado = _carregar_estado_historico(projeto_dir)
    arquivados = estado.get("arquivados") or []
    if not arquivados:
        return False, "Não há fluxo anterior no histórico para mesclar."
    anterior = arquivados.pop(0)
    ativa_atual = estado.get("ativa") or {}

    passos_mesclados = dict(anterior.get("passos_por_agente") or {})
    for ag_k, lista_p in (ativa_atual.get("passos_por_agente") or {}).items():
        base = list(passos_mesclados.get(ag_k) or [])
        hashes_base = {p.get("hash") for p in base}
        for p in lista_p:
            if p.get("hash") not in hashes_base:
                base.append(p)
                hashes_base.add(p.get("hash"))
        passos_mesclados[ag_k] = base[-6:]

    estado["ativa"] = {
        "id": anterior.get("id") or f"flow-{int(time.time())}",
        "titulo": anterior.get("titulo") or "Fluxo mesclado",
        "criado_em": anterior.get("criado_em") or datetime.now().isoformat(),
        "ultimo_prompt": ativa_atual.get("ultimo_prompt") or anterior.get("prompt") or "",
        "ultimo_prompt_hash": ativa_atual.get("ultimo_prompt_hash") or "",
        "passos_por_agente": passos_mesclados,
        "ignorar_hashes": [],
        "hashes_vistos": list(ativa_atual.get("hashes_vistos") or []),
        "ignorar_card_ids": [],
        "card_ids_vistos": list(ativa_atual.get("card_ids_vistos") or []),
        "total_nos": len((anterior.get("snapshot") or {}).get("nodes") or []),
    }
    estado["arquivados"] = arquivados
    _salvar_estado_historico(projeto_dir, estado)
    return True, f"Fluxo mesclado de volta em '{estado['ativa']['titulo']}'."


def construir_fluxo(projeto_dir: Path, dados_painel: dict = None, board: dict = None, logs: list = None, telas: dict = None, session_id: str = "live"):
    """Constrói o grafo DAG de execução (Explore Chain) do workspace ativo ou retorna um fluxo arquivado."""
    projeto_dir = Path(projeto_dir).resolve()
    if session_id and session_id != "live":
        arq = obter_fluxo_arquivado(projeto_dir, session_id)
        if arq:
            return arq

    dados_painel = dados_painel if isinstance(dados_painel, dict) else {}
    board = board if isinstance(board, dict) else {}
    logs = logs if isinstance(logs, list) else []
    telas = telas if isinstance(telas, dict) else {}

    estado_hist = _carregar_estado_historico(projeto_dir)
    ativa = estado_hist.get("ativa") or {}
    if not ativa.get("id"):
        ativa = {
            "id": f"flow-{int(time.time())}",
            "titulo": board.get("titulo") or projeto_dir.name,
            "criado_em": datetime.now().isoformat(),
            "ultimo_prompt": "",
            "ultimo_prompt_hash": "",
            "passos_por_agente": {},
            "ignorar_hashes": [],
            "hashes_vistos": [],
            "ignorar_card_ids": [],
            "card_ids_vistos": [],
            "total_nos": 0,
        }
        estado_hist["ativa"] = ativa

    # Captura a última interação do usuário no terminal da Minerva (`> ...`)
    tela_minerva = ""
    for k_t, v_t in telas.items():
        if _normalizar_nome_agente(k_t) == "minerva":
            tela_minerva = v_t or ""
            break
    prompt_minerva = _extrair_ultimo_prompt_usuario(tela_minerva)
    prompt_hash = _hash_curto(prompt_minerva) if prompt_minerva else ""

    # Sempre que chega uma NOVA interação substantiva do usuário no terminal (e o fluxo atual já tinha conteúdo),
    # arquiva o fluxo anterior no histórico (com watermark) e abre um fluxo novo limpo!
    prompt_mudou = bool(prompt_hash and prompt_hash != ativa.get("ultimo_prompt_hash"))
    ja_tem_conteudo = (ativa.get("total_nos") or 0) >= 3 or bool(ativa.get("ultimo_prompt_hash"))
    if prompt_mudou and ja_tem_conteudo and not _eh_followup_curto(prompt_minerva):
        card_ids_atuais = [str(c.get("id")) for c in (board.get("cartoes") or []) if c.get("id")]
        ativa = arquivar_e_iniciar_novo_fluxo(
            projeto_dir,
            titulo_novo=prompt_minerva,
            snapshot_atual=ativa.get("ultimo_snapshot"),
            prompt_gatilho=prompt_minerva,
            card_ids_vistos=card_ids_atuais,
        )
        estado_hist = _carregar_estado_historico(projeto_dir)

    if prompt_minerva:
        ativa["ultimo_prompt"] = prompt_minerva
        ativa["ultimo_prompt_hash"] = prompt_hash
    if not ativa.get("titulo") or ativa["titulo"] == "Novo Fluxo":
        ativa["titulo"] = (prompt_minerva or board.get("titulo") or projeto_dir.name)[:90]

    ignorar_hashes = set(ativa.get("ignorar_hashes") or [])
    ignorar_card_ids = set(ativa.get("ignorar_card_ids") or [])
    passos_memoria = ativa.get("passos_por_agente") or {}
    hashes_atuais = set(ativa.get("hashes_vistos") or [])

    agentes = dados_painel.get("agentes") or []
    quadro = dados_painel.get("quadro") or {}
    pendencias = quadro.get("pendencias") or []
    prs_bruto = dados_painel.get("prs")
    prs = []
    if isinstance(prs_bruto, list):
        prs.extend(prs_bruto)
    elif isinstance(prs_bruto, dict):
        prs.extend(prs_bruto.get("sem_dono") or prs_bruto.get("lista") or [])
    for ag in agentes:
        for pr_ag in (ag.get("prs") or []):
            if isinstance(pr_ag, dict):
                copia = dict(pr_ag)
                copia.setdefault("autor", ag.get("nome") or "")
                prs.append(copia)
    cartoes_brutos = board.get("cartoes") or []
    cartoes = [c for c in cartoes_brutos if str(c.get("id") or "") not in ignorar_card_ids]
    card_ids_desta_sessao = [str(c.get("id")) for c in cartoes if c.get("id")]

    # Índice de agentes por chave normalizada
    mapa_agentes = {}
    agente_minerva = None
    for ag in agentes:
        chave = _normalizar_nome_agente(ag.get("nome", ""))
        if chave:
            mapa_agentes[chave] = ag
        if chave == "minerva":
            agente_minerva = ag

    nodes = []
    edges = []
    node_index = {}
    arestas_vistas = set()
    seq = [0]

    def add_node(node_dict):
        nid = str(node_dict["id"])
        if nid in node_index:
            # Atualiza campos relevantes sem duplicar
            atual = node_index[nid]
            for k in ("title", "summary", "details", "status", "priority", "agent", "model", "meta"):
                if node_dict.get(k):
                    atual[k] = node_dict[k]
            return atual
        seq[0] += 1
        tipo = node_dict.get("type", "intent")
        if tipo not in TIPOS_NO:
            tipo = "intent"
        meta_tipo = TIPOS_NO[tipo]
        item = {
            "id": nid,
            "seq": seq[0],
            "type": tipo,
            "type_label": meta_tipo["label"],
            "cor": meta_tipo["cor"],
            "icone": meta_tipo["icone"],
            "title": node_dict.get("title") or nid,
            "summary": node_dict.get("summary") or "",
            "details": node_dict.get("details") or "",
            "status": node_dict.get("status") or "pending",
            "priority": node_dict.get("priority") or "",
            "agent": node_dict.get("agent") or "",
            "model": node_dict.get("model") or "",
            "branch": node_dict.get("branch") or "",
            "timestamp": node_dict.get("timestamp") or "",
            "checklist": node_dict.get("checklist") or [],
            "tags": node_dict.get("tags") or [],
            "col_hint": node_dict.get("col_hint", meta_tipo["ordem"]),
            "source": node_dict.get("source") or "auto",
            "meta": node_dict.get("meta") or {},
        }
        nodes.append(item)
        node_index[nid] = item
        return item

    def add_edge(src, dst, edge_type="intent_chain", label=None):
        src, dst = str(src), str(dst)
        if src == dst or src not in node_index or dst not in node_index:
            return
        chave = (src, dst, edge_type)
        if chave in arestas_vistas:
            return
        arestas_vistas.add(chave)
        meta_e = TIPOS_ARESTA.get(edge_type, TIPOS_ARESTA["intent_chain"])
        edges.append({
            "id": f"e-{src}-{dst}-{edge_type}",
            "from": src,
            "to": dst,
            "type": edge_type,
            "label": label or meta_e["label"],
            "cor": meta_e["cor"],
            "tracejado": meta_e["tracejado"],
        })

    # 1. Nó Raiz — Demanda (Start point)
    spec_info = _ler_resumo_spec(projeto_dir)
    titulo_board = ativa.get("titulo") or board.get("titulo") or projeto_dir.name
    total_cards = len(cartoes)
    concluidos_cards = sum(1 for c in cartoes if _status_coluna_kanban(c.get("colunaId")) == "completed")
    status_start = "completed" if (total_cards > 0 and concluidos_cards == total_cards) else "in_progress"

    resumo_start = (
        ativa.get("ultimo_prompt")
        or (spec_info["resumo"] if spec_info else f"Orquestração ativa em {projeto_dir.name} · {concluidos_cards}/{total_cards} tasks concluídas.")
    )
    add_node({
        "id": "start-demand",
        "type": "start",
        "title": titulo_board,
        "summary": resumo_start,
        "details": f"Workspace: {projeto_dir}\nTasks no Kanban: {total_cards} ({concluidos_cards} concluídas)\nAgentes mapeados: {len(agentes)}",
        "status": status_start,
        "agent": "Usuário → Minerva",
        "model": (agente_minerva or {}).get("modelo") or "",
        "col_hint": 0,
        "source": "workspace",
        "meta": {"workspace": str(projeto_dir), "total_cards": total_cards, "concluidos": concluidos_cards},
    })

    # 2. Nó de Plano / Spec (Target) — Minerva + docs/spec.md
    ancora_delegacao = "start-demand"
    cards_planejamento = []
    cards_execucao = []
    for c in cartoes:
        etiquetas = [str(e).lower() for e in (c.get("etiquetas") or [])]
        ag_c = _normalizar_nome_agente(c.get("agente", ""))
        if ag_c == "minerva" and any(t in etiquetas for t in ("spec", "setup", "minerva", "adr", "grill-me", "conselho")):
            cards_planejamento.append(c)
        else:
            cards_execucao.append(c)

    if spec_info or agente_minerva or cards_planejamento:
        minerva_missao = ((agente_minerva or {}).get("missao") or {}).get("texto") or ""
        minerva_ativ = (agente_minerva or {}).get("atividade") or (agente_minerva or {}).get("ultima_fala") or ""
        resumo_target = minerva_ativ or (spec_info["resumo"] if spec_info else minerva_missao) or "Planejamento, decomposição de tasks e alocação do Team CODES."
        if cards_planejamento and not minerva_ativ:
            resumo_target = cards_planejamento[-1].get("descricao") or cards_planejamento[-1].get("titulo") or resumo_target

        status_target = "completed"
        if agente_minerva and agente_minerva.get("estado") == "trabalhando":
            status_target = "in_progress"
        elif any(_status_coluna_kanban(c.get("colunaId")) != "completed" for c in cards_planejamento):
            status_target = "in_progress"
        elif not cards_planejamento and total_cards == 0:
            status_target = "in_progress"

        detalhes_target = []
        if spec_info:
            detalhes_target.append(f"Spec: {spec_info['caminho']}")
            if spec_info["secoes"]:
                detalhes_target.append("Seções: " + " · ".join(spec_info["secoes"]))
        if minerva_ativ:
            detalhes_target.append(f"Atividade atual: {minerva_ativ}")
        for cp in cards_planejamento:
            detalhes_target.append(f"[{cp.get('id')}] {cp.get('titulo')}")

        add_node({
            "id": "target-minerva",
            "type": "target",
            "title": (spec_info["titulo"] if spec_info else "Plano & Orquestração Minerva"),
            "summary": resumo_target[:220],
            "details": "\n".join(detalhes_target),
            "status": status_target,
            "agent": "Minerva",
            "model": (agente_minerva or {}).get("modelo") or "",
            "tags": ["spec", "orquestração"],
            "col_hint": 1,
            "source": "minerva",
        })
        add_edge("start-demand", "target-minerva", "derive", "Derive")
        ancora_delegacao = "target-minerva"

    # 3. Nós de Delegação / Tasks (Intent) — vindos do .kanban/board.json
    # Mantemos os mais relevantes na ordem do fluxo (em progresso / revisão / a fazer / concluídos recentes)
    tasks_por_agente = {}
    ultimo_intent_por_agente = {}

    for c in cards_execucao[:24]:
        cid = str(c.get("id") or f"task-{seq[0]}")
        nid = f"task-{cid}"
        status = _status_coluna_kanban(c.get("colunaId"))
        prio = PRIORIDADE_TAG.get(str(c.get("prioridade") or "").lower(), "P6")
        ag_nome = c.get("agente") or "Não atribuído"
        ag_chave = _normalizar_nome_agente(ag_nome)
        ag_vivo = mapa_agentes.get(ag_chave) or {}

        checklist = c.get("checklist") or []
        chk_done = sum(1 for item in checklist if item.get("concluido"))
        chk_txt = f" ({chk_done}/{len(checklist)} itens)" if checklist else ""

        add_node({
            "id": nid,
            "type": "intent",
            "title": f"{cid} · {c.get('titulo') or 'Task'}",
            "summary": (c.get("descricao") or c.get("titulo") or "")[:220],
            "details": (c.get("descricao") or "") + (f"\nChecklist: {chk_done}/{len(checklist)} concluídos" if checklist else ""),
            "status": status,
            "priority": prio,
            "agent": ag_nome,
            "model": ag_vivo.get("modelo") or "",
            "branch": ag_vivo.get("branch") or "",
            "checklist": checklist,
            "tags": (c.get("etiquetas") or [])[:4],
            "col_hint": 2 if ancora_delegacao == "target-minerva" else 1,
            "source": "kanban",
            "meta": {"card_id": cid, "coluna": c.get("colunaId"), "checklist_label": chk_txt.strip()},
        })
        add_edge(ancora_delegacao, nid, "intent_chain", "Delegação")
        if ag_chave:
            tasks_por_agente.setdefault(ag_chave, []).append(nid)
            ultimo_intent_por_agente[ag_chave] = nid

    # 4. Passos reais ao vivo extraídos das telas dos terminais do Maestri (pensamentos, comandos, delegações, bloqueios, entregas)
    delegacao_minerva_por_alvo = {}

    # Processa Minerva primeiro para que delegações sirvam de âncora para os demais agentes
    agentes_ordenados = sorted(
        agentes,
        key=lambda a: 0 if _normalizar_nome_agente(a.get("nome", "")) == "minerva" else 1,
    )

    for ag in agentes_ordenados:
        ag_nome = ag.get("nome") or "Agente"
        ag_chave = _normalizar_nome_agente(ag_nome)
        texto_tela = telas.get(ag_nome) or ""
        passos_tela = _extrair_passos_terminal(ag_nome, texto_tela, ag)

        # Mescla passos recém-lidos na memória da sessão ativa usando hash estável (não sobrescreve passos antigos e ignora hashes pré-reset)
        chave_mem = ag_chave or ag_nome.lower()
        acumulados = list(passos_memoria.get(chave_mem) or [])
        idx_por_hash = {p.get("hash"): i for i, p in enumerate(acumulados) if p.get("hash")}

        for passo in passos_tela:
            h = _hash_curto(f"{chave_mem}|{passo['type']}|{passo['title'][:52]}|{passo['summary'][:64]}")
            hashes_atuais.add(h)
            if h in ignorar_hashes:
                continue
            passo_com_hash = dict(passo)
            passo_com_hash["hash"] = h
            if h in idx_por_hash:
                acumulados[idx_por_hash[h]]["status"] = passo["status"]
            else:
                idx_por_hash[h] = len(acumulados)
                acumulados.append(passo_com_hash)

        if len(acumulados) > 5:
            acumulados = acumulados[-5:]
        passos_memoria[chave_mem] = acumulados

        if acumulados:
            # Escolhe o nó pai inicial da cadeia deste agente
            pai_atual = ancora_delegacao
            if ag_chave != "minerva":
                for tid in tasks_por_agente.get(ag_chave, []):
                    if node_index[tid]["status"] == "in_progress":
                        pai_atual = tid
                        break
                else:
                    if ultimo_intent_por_agente.get(ag_chave):
                        pai_atual = ultimo_intent_por_agente[ag_chave]
                    elif delegacao_minerva_por_alvo.get(ag_chave):
                        pai_atual = delegacao_minerva_por_alvo[ag_chave]

            for passo in acumulados:
                pid_no = f"live-{chave_mem}-{passo['hash']}"
                col_pai = node_index[pai_atual]["col_hint"] if pai_atual in node_index else 1
                add_node({
                    "id": pid_no,
                    "type": passo["type"],
                    "title": passo["title"],
                    "summary": passo["summary"],
                    "details": passo["details"],
                    "status": passo["status"],
                    "priority": passo.get("priority") or "",
                    "agent": ag_nome,
                    "model": ag.get("modelo") or "",
                    "branch": ag.get("branch") or "",
                    "col_hint": min(6, col_pai + 1),
                    "source": "terminal-live",
                    "meta": {"estado": ag.get("estado"), "contexto_pct": ag.get("contexto_pct")},
                })
                add_edge(pai_atual, pid_no, passo.get("edge_type") or "output")
                if ag_chave == "minerva" and passo.get("alvo_delegado"):
                    delegacao_minerva_por_alvo[passo["alvo_delegado"]] = pid_no
                pai_atual = pid_no

            # Se o agente tiver aviso de limite/erro, liga ao último passo
            if ag.get("aviso"):
                gid = f"gate-aviso-{ag_chave or seq[0]}"
                add_node({
                    "id": gid,
                    "type": "gate",
                    "title": f"Alerta · {ag_nome}",
                    "summary": str(ag.get("aviso"))[:220],
                    "details": f"Aviso detectado no terminal de {ag_nome}: {ag.get('aviso')}",
                    "status": "blocked",
                    "priority": "P9",
                    "agent": ag_nome,
                    "model": ag.get("modelo") or "",
                    "col_hint": min(6, node_index[pai_atual]["col_hint"] + 1),
                    "source": "terminal-alert",
                })
                add_edge(pai_atual, gid, "gate", "Gate")
            continue

        # Fallback quando não há buffer da tela, mas há sinal no dados.json
        atividade = (ag.get("atividade") or "").strip()
        ultima_fala = (ag.get("ultima_fala") or "").strip()
        estado = ag.get("estado") or "sem_leitura"
        missao_txt = ((ag.get("missao") or {}).get("texto") or "").strip()

        tem_sinal = bool(atividade or ultima_fala or estado in ("trabalhando", "ocioso", "esperando"))
        if not tem_sinal and not ag.get("aviso"):
            continue
        if ag_chave == "minerva" and not atividade and not ultima_fala:
            continue

        fid = f"fact-{ag_chave or seq[0]}"
        resumo_fact = atividade or ultima_fala or missao_txt or f"Estado atual: {estado}"
        status_fact = "in_progress" if estado == "trabalhando" else ("completed" if estado == "ocioso" else "pending")

        detalhes_fact = [f"Agente: {ag_nome} ({ag.get('ferramenta_nome') or ag.get('ferramenta') or 'CLI'})"]
        if ag.get("modelo"):
            detalhes_fact.append(f"Modelo: {ag.get('modelo')}")
        if ag.get("branch"):
            detalhes_fact.append(f"Branch: {ag.get('branch')}")
        if ag.get("contexto_pct") is not None:
            detalhes_fact.append(f"Contexto usado: {ag.get('contexto_pct')}%")
        if atividade:
            detalhes_fact.append(f"Atividade: {atividade}")
        if ultima_fala:
            detalhes_fact.append(f"Última fala: {ultima_fala}")

        add_node({
            "id": fid,
            "type": "fact",
            "title": f"{ag_nome} · Execução ao vivo",
            "summary": resumo_fact[:220],
            "details": "\n".join(detalhes_fact),
            "status": status_fact,
            "agent": ag_nome,
            "model": ag.get("modelo") or "",
            "branch": ag.get("branch") or "",
            "col_hint": 3,
            "source": "terminal",
            "meta": {"estado": estado, "contexto_pct": ag.get("contexto_pct")},
        })

        pai_fact = delegacao_minerva_por_alvo.get(ag_chave) or ancora_delegacao
        for tid in tasks_por_agente.get(ag_chave, []):
            if node_index[tid]["status"] == "in_progress":
                pai_fact = tid
                break
        else:
            if ultimo_intent_por_agente.get(ag_chave):
                pai_fact = ultimo_intent_por_agente[ag_chave]
        add_edge(pai_fact, fid, "output", "Output")

        if ag.get("aviso"):
            gid = f"gate-aviso-{ag_chave or seq[0]}"
            add_node({
                "id": gid,
                "type": "gate",
                "title": f"Alerta · {ag_nome}",
                "summary": str(ag.get("aviso"))[:220],
                "details": f"Aviso detectado no terminal de {ag_nome}: {ag.get('aviso')}",
                "status": "blocked",
                "priority": "P9",
                "agent": ag_nome,
                "model": ag.get("modelo") or "",
                "col_hint": 4,
                "source": "terminal-alert",
            })
            add_edge(fid, gid, "gate", "Gate")

    # 5. Nós de Gate / Aprovação Pendente ("Precisa de Você")
    for idx, pend in enumerate(pendencias[:6]):
        pid = f"gate-pend-{pend.get('id') or idx}"
        ag_p = pend.get("agente") or "Minerva"
        add_node({
            "id": pid,
            "type": "gate",
            "title": pend.get("texto") or "Aprovação Pendente",
            "summary": (pend.get("motivo") or "Aguardando validação humana no Painel.")[:220],
            "details": "\n".join(pend.get("passos") or []) or (pend.get("motivo") or ""),
            "status": "blocked",
            "priority": "P9",
            "agent": ag_p,
            "col_hint": 3,
            "source": "approval",
            "meta": {"pendencia_id": pend.get("id")},
        })
        ag_chave = _normalizar_nome_agente(ag_p)
        pai_gate = ultimo_intent_por_agente.get(ag_chave) or ancora_delegacao
        add_edge(pai_gate, pid, "gate", "Aprovação")

    # 6. Nós de Entrega / Prova (Proof) — PRs abertos/verificados ou resumo de conclusão
    for idx, pr in enumerate(prs[:6]):
        pr_num = pr.get("numero") or pr.get("number") or idx
        pr_id = f"proof-pr-{pr_num}"
        pr_titulo = pr.get("titulo") or pr.get("title") or f"PR #{pr_num}"
        ci_ok = str(pr.get("ci") or "").lower() in ("passou", "success", "verde", "ok")
        add_node({
            "id": pr_id,
            "type": "proof",
            "title": f"PR #{pr_num} · {pr_titulo}",
            "summary": f"Branch: {pr.get('branch') or '-'} · CI: {pr.get('ci') or 'pendente'}",
            "details": json.dumps(pr, ensure_ascii=False, indent=2),
            "status": "completed" if ci_ok else "in_progress",
            "agent": pr.get("autor") or "Team CODES",
            "branch": pr.get("branch") or "",
            "col_hint": 4,
            "source": "pr",
        })
        pai_pr = ancora_delegacao
        for ag_chave, tid in ultimo_intent_por_agente.items():
            if pr.get("autor") and ag_chave in _normalizar_nome_agente(pr.get("autor")):
                pai_pr = tid
                break
        add_edge(pai_pr, pr_id, "proof", "Proof")

    # Se não houver PRs mas houver tasks concluídas no Kanban, cria um nó consolidador de entregas
    concluidas_exec = [n for n in nodes if n["type"] == "intent" and n["source"] == "kanban" and n["status"] == "completed"]
    if not prs and cards_execucao and concluidas_exec:
        add_node({
            "id": "proof-deliverables",
            "type": "proof",
            "title": f"Entregas Concluídas ({len(concluidas_exec)}/{len(cards_execucao)})",
            "summary": ", ".join(n["meta"].get("card_id", n["id"]) for n in concluidas_exec[:6]),
            "details": "\n".join(f"✓ {n['title']}" for n in concluidas_exec),
            "status": "completed" if len(concluidas_exec) == len(cards_execucao) else "in_progress",
            "agent": "Team CODES",
            "col_hint": 4,
            "source": "kanban-summary",
        })
        for n in concluidas_exec[:6]:
            add_edge(n["id"], "proof-deliverables", "proof", "Proof")

    # 7. Eventos explícitos de `.agents/flow.jsonl` (enriquecimento fino: pensamentos, descobertas, provas)
    eventos_jsonl = _carregar_eventos_jsonl(projeto_dir)
    for ev in eventos_jsonl:
        ev_id = str(ev.get("id") or f"evt-{seq[0]}")
        parents = ev.get("parents") or []
        col_ev = TIPOS_NO.get(ev.get("type", "fact"), TIPOS_NO["fact"])["ordem"]
        for p in parents:
            if str(p) in node_index:
                col_ev = max(col_ev, node_index[str(p)]["col_hint"] + 1)

        add_node({
            "id": ev_id,
            "type": ev.get("type") or "fact",
            "title": ev.get("title") or "Evento",
            "summary": ev.get("summary") or "",
            "details": ev.get("details") or ev.get("summary") or "",
            "status": ev.get("status") or "in_progress",
            "priority": ev.get("priority") or "",
            "agent": ev.get("agent") or "Minerva",
            "model": ev.get("model") or "",
            "timestamp": ev.get("timestamp") or "",
            "col_hint": col_ev,
            "source": "flow.jsonl",
        })
        if parents:
            for p in parents:
                if str(p) in node_index:
                    add_edge(str(p), ev_id, ev.get("edge_type") or "output", ev.get("edge_label"))
        else:
            add_edge(ancora_delegacao, ev_id, ev.get("edge_type") or "output", ev.get("edge_label"))

    # 8. Calcula layout DAG esquerda -> direita (col, row)
    # Refina colunas respeitando profundidade topológica das arestas
    for _ in range(4):
        for e in edges:
            n_from = node_index.get(e["from"])
            n_to = node_index.get(e["to"])
            if n_from and n_to and n_to["col_hint"] <= n_from["col_hint"]:
                n_to["col_hint"] = min(6, n_from["col_hint"] + 1)

    colunas_map = {}
    for n in nodes:
        c = int(n.get("col_hint", 0))
        colunas_map.setdefault(c, []).append(n)

    # Normaliza índices de coluna sem buracos (0, 1, 2, ...)
    cols_ordenadas = sorted(colunas_map.keys())
    col_remap = {c_ant: idx for idx, c_ant in enumerate(cols_ordenadas)}

    CARD_W = 264
    CARD_H = 128
    GAP_X = 110
    GAP_Y = 26
    MARGIN_X = 48
    MARGIN_Y = 56

    max_rows = max((len(v) for v in colunas_map.values()), default=1)
    altura_total = max_rows * (CARD_H + GAP_Y)

    for c_ant in cols_ordenadas:
        lista_col = colunas_map[c_ant]
        # Ordena dentro da coluna: em progresso primeiro, depois blocked, pending, completed
        peso_status = {"in_progress": 0, "blocked": 1, "pending": 2, "completed": 3}
        lista_col.sort(key=lambda x: (peso_status.get(x["status"], 4), x["seq"]))

        c_idx = col_remap[c_ant]
        col_h = len(lista_col) * CARD_H + max(0, len(lista_col) - 1) * GAP_Y
        offset_y = MARGIN_Y + max(0, (altura_total - col_h) / 2)

        for r_idx, n in enumerate(lista_col):
            n["col"] = c_idx
            n["row"] = r_idx
            n["x"] = int(MARGIN_X + c_idx * (CARD_W + GAP_X))
            n["y"] = int(offset_y + r_idx * (CARD_H + GAP_Y))

    contagem_tipos = {}
    contagem_status = {"in_progress": 0, "completed": 0, "pending": 0, "blocked": 0}
    for n in nodes:
        contagem_tipos[n["type"]] = contagem_tipos.get(n["type"], 0) + 1
        st = n["status"]
        if st in contagem_status:
            contagem_status[st] += 1

    resultado = {
        "workspace": str(projeto_dir),
        "nome": projeto_dir.name,
        "atualizadoEm": int(time.time() * 1000),
        "session_id": "live",
        "session_ativa": True,
        "session_titulo": ativa.get("titulo") or projeto_dir.name,
        "layout": {"card_w": CARD_W, "card_h": CARD_H, "cols": len(cols_ordenadas)},
        "tipos_no": TIPOS_NO,
        "tipos_aresta": TIPOS_ARESTA,
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "total_nos": len(nodes),
            "total_arestas": len(edges),
            "por_tipo": contagem_tipos,
            "por_status": contagem_status,
            "tem_flow_jsonl": len(eventos_jsonl) > 0,
            "eventos_jsonl": len(eventos_jsonl),
        },
    }

    # Persiste estado da sessão ativa (memória de passos + watermark + snapshot para auto-arquivo)
    ativa["passos_por_agente"] = passos_memoria
    ativa["hashes_vistos"] = list(hashes_atuais)[-200:]
    ativa["card_ids_vistos"] = list(set(ativa.get("card_ids_vistos") or []) | set(card_ids_desta_sessao))[-120:]
    ativa["total_nos"] = len(nodes)
    ativa["ultimo_snapshot"] = {
        "workspace": resultado["workspace"],
        "nome": resultado["nome"],
        "atualizadoEm": resultado["atualizadoEm"],
        "layout": resultado["layout"],
        "nodes": nodes,
        "edges": edges,
        "stats": resultado["stats"],
    }
    estado_hist["ativa"] = ativa
    _salvar_estado_historico(projeto_dir, estado_hist)

    resultado["sessions"] = listar_sessoes_fluxo(projeto_dir)
    return resultado


def despachar_no_fluxo(agente: str, titulo_no: str, prompt_custom: str):
    """Envia uma instrução contextualizada de um nó do fluxo para um agente via Maestri CLI."""
    if not agente or agente.lower() == "humano":
        return False, "Selecione um agente válido para despachar."
    if not prompt_custom or not prompt_custom.strip():
        return False, "Informe a instrução antes de enviar."

    from terminais import resolver_binario_maestri
    cli = resolver_binario_maestri()
    mensagem = f"[Fluxo: {titulo_no}] {prompt_custom.strip()}" if titulo_no else prompt_custom.strip()

    try:
        proc = subprocess.Popen(
            [cli, "ask", agente, mensagem],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return True, f"Instrução enviada para {agente} (PID {proc.pid})."
    except Exception as e:
        return False, f"Falha ao despachar para {agente}: {str(e)}"

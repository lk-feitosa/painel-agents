#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Painel de Agentes - Monitor em tempo real para o Maestri e terminais.

Multiplataforma: Windows, Fedora/Linux e macOS.
Inclui:
  - Coleta de agentes no Maestri/Tmux com status, contexto, missão e atividade;
  - Descoberta multiplataforma de contas e cotas 3D (Antigravity, Codex, Claude Code);
  - Sincronização automática do Kanban (.kanban/board.json -> publico/kanban.json);
  - Descoberta de Skills & MCPs ativos no projeto ("Ecossistema do Projeto");
  - Gerenciador Inteligente de Portas (IPv4 + IPv6 exclusivo, /health, anti-colisão e mapa de portas em docs/ports.md).
"""
import argparse
import base64
import http.server
import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Adiciona a pasta lib/ ao sys.path
RAIZ = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(RAIZ / "lib"))

import comum
import cotas
import leitor
import arquitetura
from terminais import obter_terminais

NOME_FERRAMENTA = {
    "agy": "Antigravity",
    "codex": "Codex",
    "claude": "Claude Code",
    "auto": "Agente IA",
}

MAPA_ROLES_MODELOS = {
    "minerva": ("Antigravity", "Gemini 4 Hydrogen (Medium)"),
    "orquestrador": ("Antigravity", "Gemini 4 Hydrogen (Medium)"),
    "forja": ("Antigravity", "Gemini 4 Hydrogen (Medium)"),
    "back-end": ("Codex", "gpt-6-luna"),
    "backend": ("Codex", "gpt-6-luna"),
    "prisma": ("Antigravity", "Claude Sonnet 5.5 (Medium)"),
    "front-end": ("Antigravity", "Claude Sonnet 5.5 (Medium)"),
    "frontend": ("Antigravity", "Claude Sonnet 5.5 (Medium)"),
    "sonda": ("Codex", "gpt-6-luna"),
    "test": ("Codex", "gpt-6-luna"),
    "qa": ("Codex", "gpt-6-luna"),
    "argos": ("Antigravity", "Claude Sonnet 5.5 (Medium)"),
    "review": ("Antigravity", "Claude Sonnet 5.5 (Medium)"),
    "gatekeeper": ("Antigravity", "Claude Sonnet 5.5 (Medium)"),
    "bakeneko": ("Antigravity", "Gemini 4 Hydrogen (Medium)"),
}

HISTORICO_LOGS = []
ESTADO_ANTERIOR_CARTOES = {}

def carregar_logs(projeto_dir):
    """Carrega logs persistidos em .maestri/activity.json."""
    global HISTORICO_LOGS
    if HISTORICO_LOGS:
        return HISTORICO_LOGS
    arq = projeto_dir / ".maestri" / "activity.json"
    if arq.exists():
        try:
            HISTORICO_LOGS = json.loads(arq.read_text(encoding="utf-8"))
            return HISTORICO_LOGS
        except Exception:
            pass
    # Logs iniciais de boas-vindas caso ainda não haja histórico
    agora_iso = datetime.now(timezone.utc).isoformat()
    HISTORICO_LOGS = [
        {
            "id": "log-init-1",
            "timestamp": agora_iso,
            "autor": "Minerva",
            "acao": "Atendeu solicitação do usuário",
            "detalhe": "Pronta para planejar, rodar grill-me e orquestrar o workspace",
            "tipo": "info",
        },
        {
            "id": "log-init-2",
            "timestamp": agora_iso,
            "autor": "Sistema",
            "acao": "Painel de Agentes conectado ao Maestri",
            "detalhe": "Monitoramento em tempo real e telemetria de cotas ativos na porta 3333",
            "tipo": "sucesso",
        },
    ]
    return HISTORICO_LOGS

def registrar_log(projeto_dir, autor, acao, detalhe="", tipo="info"):
    """Registra novo evento na memória e persiste em .maestri/activity.json."""
    global HISTORICO_LOGS
    agora_iso = datetime.now(timezone.utc).isoformat()
    evento = {
        "id": f"log-{int(time.time() * 1000)}",
        "timestamp": agora_iso,
        "autor": autor,
        "acao": acao,
        "detalhe": detalhe,
        "tipo": tipo,
    }
    HISTORICO_LOGS.insert(0, evento)
    if len(HISTORICO_LOGS) > 100:
        HISTORICO_LOGS.pop()
    try:
        pasta_m = projeto_dir / ".maestri"
        pasta_m.mkdir(parents=True, exist_ok=True)
        (pasta_m / "activity.json").write_text(json.dumps(HISTORICO_LOGS[:50], ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return evento

ESTADO_GLOBAL = {
    "terminais": None,
    "pasta_saida": RAIZ / "publico",
    "workspace_projeto": None,
    "porta_ativa": 3333,
    "cache_portas": {"lido_em": 0.0, "lista": []},
}


def porta_em_uso_qualquer_pilha(porta):
    """Retorna True se houver qualquer processo escutando na porta em IPv4 (127.0.0.1) OU IPv6 (::1)."""
    # 1. Testa conexão ativa em IPv4
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s4:
        s4.settimeout(0.35)
        if s4.connect_ex(("127.0.0.1", porta)) == 0:
            return True
    # 2. Testa conexão ativa em IPv6 (no Windows, localhost resolve primeiro para ::1)
    if socket.has_ipv6:
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s6:
                s6.settimeout(0.35)
                if s6.connect_ex(("::1", porta)) == 0:
                    return True
        except OSError:
            pass
    return False


def porta_realmente_livre(porta):
    """Garante que a porta não está ocupada nem em IPv4 nem em IPv6 e aceita bind exclusivo."""
    if porta_em_uso_qualquer_pilha(porta):
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        elif sys.platform != "win32":
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            except OSError:
                pass
        try:
            s.bind(("127.0.0.1", porta))
            return True
        except OSError:
            return False


def _caminhos_iguais(a, b):
    if not a or not b:
        return False
    try:
        pa = str(Path(a).resolve())
        pb = str(Path(b).resolve())
        return pa.lower() == pb.lower() if sys.platform == "win32" else pa == pb
    except Exception:
        return str(a).strip().lower() == str(b).strip().lower()


def consultar_health_painel(porta):
    """Verifica se a porta já está rodando uma instância legítima do nosso painel-agents."""
    for host in ("127.0.0.1", "[::1]"):
        try:
            req = urllib.request.Request(f"http://{host}:{porta}/health", method="GET")
            with urllib.request.urlopen(req, timeout=0.6) as resp:
                if resp.status == 200:
                    dados = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    if isinstance(dados, dict) and dados.get("servico") == "painel-agents":
                        return dados
        except Exception:
            continue
    return None


def achar_porta_inteligente(porta_preferida=3333, max_tentativas=40):
    """Encontra a porta preferida se estiver 100% livre (IPv4 e IPv6) ou salta para a próxima livre."""
    for candidata in range(porta_preferida, porta_preferida + max_tentativas):
        if porta_realmente_livre(candidata):
            return candidata
    return porta_preferida + max_tentativas


def _extrair_workspace_de_cmd(cmd_pr: str) -> str | None:
    """Extrai o nome do workspace/projeto a partir de argumentos --projeto ou caminhos comuns na CommandLine."""
    if not cmd_pr:
        return None
    m = re.search(r'--projeto\s+(?:"([^"]+)"|\'([^\']+)\'|(\S+))', cmd_pr, re.I)
    if m:
        caminho = next((g for g in m.groups() if g), "")
        if caminho:
            nome = Path(caminho.rstrip("\\/")).name
            if nome:
                return nome
    return None


def escanear_portas_ativas(porta_painel, projeto_dir):
    """Escaneia as portas TCP locais (3000..9999) e classifica entre Projeto Ativo, Outros Workspaces e Apps Externos."""
    agora = time.time()
    cache = ESTADO_GLOBAL["cache_portas"]
    if agora - cache["lido_em"] < 15.0 and cache["lista"]:
        return cache["lista"]

    flags_oculto = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    portas_detectadas = {}
    nome_proj = projeto_dir.name if projeto_dir else "Projeto"
    # Sempre inclui o próprio Painel e o Kanban nas portas ativas
    portas_detectadas[porta_painel] = {
        "porta": porta_painel,
        "endereco": "127.0.0.1",
        "pid": os.getpid(),
        "processo": "python (painel-agents)",
        "servico": "Painel de Agentes (Telemetria & Cotas)",
        "escopo": "projeto",
        "workspace": nome_proj,
        "url": f"http://localhost:{porta_painel}/",
        "urls_extras": [
            {"rotulo": "Painel", "url": f"http://localhost:{porta_painel}/"},
        ],
        "status": "Ativo · Exclusivo",
    }

    porta_kanban = ESTADO_GLOBAL.get("porta_kanban")
    if porta_kanban:
        portas_detectadas[porta_kanban] = {
            "porta": porta_kanban,
            "endereco": "127.0.0.1",
            "pid": os.getpid(),
            "processo": "python (painel-agents)",
            "servico": "Kanban Minimalista do Projeto",
            "escopo": "projeto",
            "workspace": nome_proj,
            "url": f"http://localhost:{porta_kanban}/",
            "urls_extras": [
                {"rotulo": "Kanban", "url": f"http://localhost:{porta_kanban}/"},
            ],
            "status": "Ativo · Exclusivo",
        }

    if sys.platform == "win32":
        ps_cmd = (
            "Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | "
            "Where-Object { $_.LocalPort -ge 3000 -and $_.LocalPort -le 9999 } | "
            "Select-Object LocalAddress, LocalPort, OwningProcess | ConvertTo-Json -Compress"
        )
        try:
            p = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=4,
                text=True,
                encoding="utf-8",
                errors="ignore",
                creationflags=flags_oculto,
            )
            if p.returncode == 0 and p.stdout.strip():
                bruto = json.loads(p.stdout.strip())
                if isinstance(bruto, dict):
                    bruto = [bruto]
                pids = sorted({int(x["OwningProcess"]) for x in bruto if x.get("OwningProcess")})
                mapa_proc = {}
                if pids:
                    filtro = " OR ".join(f"ProcessId={pid}" for pid in pids[:25])
                    ps_proc = (
                        f"Get-CimInstance Win32_Process -Filter '{filtro}' -ErrorAction SilentlyContinue | "
                        "Select-Object ProcessId, Name, CommandLine | ConvertTo-Json -Compress"
                    )
                    p2 = subprocess.run(
                        ["powershell", "-NoProfile", "-Command", ps_proc],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        timeout=4,
                        text=True,
                        encoding="utf-8",
                        errors="ignore",
                        creationflags=flags_oculto,
                    )
                    if p2.returncode == 0 and p2.stdout.strip():
                        procs = json.loads(p2.stdout.strip())
                        if isinstance(procs, dict):
                            procs = [procs]
                        for pr in procs:
                            mapa_proc[int(pr["ProcessId"])] = {
                                "nome": pr.get("Name") or "processo",
                                "cmd": pr.get("CommandLine") or "",
                            }

                for item in bruto:
                    porta = int(item.get("LocalPort", 0))
                    pid = int(item.get("OwningProcess", 0))
                    end = item.get("LocalAddress") or "127.0.0.1"
                    if not porta or (porta == porta_painel and pid == os.getpid()):
                        continue
                    info_pr = mapa_proc.get(pid, {"nome": f"PID {pid}", "cmd": ""})
                    nome_pr = info_pr["nome"]
                    cmd_pr = info_pr["cmd"]
                    cmd_proj_match = str(projeto_dir).lower() in cmd_pr.lower()
                    eh_outro_painel = ("painel.py" in cmd_pr.lower() or "kanban.py" in cmd_pr.lower()) and not cmd_proj_match
                    eh_proj = (
                        cmd_proj_match
                        or ((not eh_outro_painel) and "painel-agents" in cmd_pr.lower())
                        or (not eh_outro_painel and projeto_dir.name.lower() in cmd_pr.lower())
                    )
                    ws_outro = None if eh_proj else _extrair_workspace_de_cmd(cmd_pr)
                    eh_outro_ws = (not eh_proj) and (eh_outro_painel or bool(ws_outro))
                    # Nome amigável do serviço
                    if "painel.py" in cmd_pr.lower():
                        servico = "Painel de Agentes"
                    elif "kanban.py" in cmd_pr.lower():
                        servico = "Kanban Minimalista"
                    elif "http.server" in cmd_pr.lower():
                        servico = f"Servidor HTTP Python ({nome_pr})"
                    elif "anydesk" in nome_pr.lower():
                        servico = "AnyDesk (Serviço Local)"
                    elif "googledrive" in nome_pr.lower():
                        servico = "Google Drive FS"
                    elif "galaxy" in nome_pr.lower():
                        servico = "GOG Galaxy Communication"
                    elif "node" in nome_pr.lower() or "bun" in nome_pr.lower():
                        servico = f"Servidor Node/Bun ({nome_pr})"
                    else:
                        servico = nome_pr

                    escopo_item = "projeto" if eh_proj else ("outro_projeto" if eh_outro_ws else "externo")
                    workspace_item = nome_proj if eh_proj else (ws_outro or "Outro Workspace" if eh_outro_ws else "Portas Externas")
                    status_item = (
                        "Ativo no Projeto"
                        if eh_proj
                        else ("Outro Workspace" if eh_outro_ws else "Porta Externa Ocupada")
                    )

                    chave = porta
                    if chave not in portas_detectadas:
                        portas_detectadas[chave] = {
                            "porta": porta,
                            "endereco": end,
                            "pid": pid,
                            "processo": nome_pr,
                            "servico": servico,
                            "escopo": escopo_item,
                            "workspace": workspace_item,
                            "url": f"http://localhost:{porta}" if ("http" in servico.lower() or eh_proj or eh_outro_ws) else None,
                            "status": status_item,
                        }
        except Exception:
            pass
    else:
        # Scanner nativo de portas TCP no Linux / macOS via `ss -tlnp`
        try:
            p = subprocess.run(
                ["ss", "-tlnp"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=3,
                text=True,
                encoding="utf-8",
                errors="ignore",
            )
            if p.returncode == 0 and p.stdout:
                for linha in p.stdout.splitlines()[1:]:
                    partes = linha.split()
                    if len(partes) < 4:
                        continue
                    local_addr = partes[3]
                    if ":" not in local_addr:
                        continue
                    end_raw, porta_str = local_addr.rsplit(":", 1)
                    if not porta_str.isdigit():
                        continue
                    porta = int(porta_str)
                    if porta < 3000 or porta > 9999 or porta in portas_detectadas:
                        continue
                    end = end_raw.strip("[]") or "127.0.0.1"
                    if end in ("*", "0.0.0.0", "::"):
                        end = "127.0.0.1"
                    m_proc = re.search(r'\("([^"]+)",pid=(\d+)', linha)
                    nome_pr = m_proc.group(1) if m_proc else "processo"
                    pid = int(m_proc.group(2)) if m_proc else 0
                    cmd_pr = ""
                    if pid:
                        try:
                            cmd_pr = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()
                        except Exception:
                            pass
                    eh_proj = (
                        "painel-agents" in cmd_pr.lower()
                        or "kanban-agents" in cmd_pr.lower()
                        or str(projeto_dir).lower() in cmd_pr.lower()
                        or projeto_dir.name.lower() in cmd_pr.lower()
                    )
                    if "painel.py" in cmd_pr.lower():
                        servico = "Painel de Agentes"
                        eh_proj = True
                    elif "kanban.py" in cmd_pr.lower():
                        servico = "Kanban Minimalista do Projeto"
                        eh_proj = True
                    elif "uvicorn" in cmd_pr.lower() or "fastapi" in cmd_pr.lower():
                        servico = f"API FastAPI / Uvicorn ({nome_pr})"
                    elif "vite" in cmd_pr.lower():
                        servico = f"Vite Dev Server ({nome_pr})"
                    elif "qdrant" in nome_pr.lower() or "qdrant" in cmd_pr.lower():
                        servico = "Qdrant Vector DB"
                    elif "node" in nome_pr.lower() or "bun" in nome_pr.lower():
                        servico = f"Servidor Node/Bun ({nome_pr})"
                    elif "python" in nome_pr.lower():
                        servico = f"Serviço Python ({nome_pr})"
                    else:
                        servico = nome_pr

                    portas_detectadas[porta] = {
                        "porta": porta,
                        "endereco": end,
                        "pid": pid,
                        "processo": nome_pr,
                        "servico": servico,
                        "escopo": "projeto" if eh_proj else "externo",
                        "url": f"http://localhost:{porta}" if ("http" in servico.lower() or "vite" in servico.lower() or "api" in servico.lower() or eh_proj) else None,
                        "status": "Ativo no Projeto" if eh_proj else "Porta Externa Ocupada",
                    }
        except Exception:
            pass

        # Fallback macOS (darwin) via `lsof -iTCP -sTCP:LISTEN -P -n` (já que macOS não possui `ss` nem `/proc`)
        if sys.platform == "darwin" and len(portas_detectadas) <= 2:
            try:
                p_lsof = subprocess.run(
                    ["lsof", "-iTCP", "-sTCP:LISTEN", "-P", "-n"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                )
                if p_lsof.returncode == 0 and p_lsof.stdout:
                    for linha in p_lsof.stdout.splitlines()[1:]:
                        partes = linha.split()
                        if len(partes) < 9:
                            continue
                        nome_pr = partes[0]
                        pid = int(partes[1]) if partes[1].isdigit() else 0
                        addr_col = partes[8]
                        if ":" not in addr_col:
                            continue
                        end_raw, porta_str = addr_col.rsplit(":", 1)
                        if not porta_str.isdigit():
                            continue
                        porta = int(porta_str)
                        if porta < 3000 or porta > 9999 or porta in portas_detectadas:
                            continue
                        end = end_raw.strip("[]") or "127.0.0.1"
                        if end in ("*", "0.0.0.0", "::"):
                            end = "127.0.0.1"
                        cmd_pr = ""
                        if pid:
                            try:
                                p_ps = subprocess.run(
                                    ["ps", "-p", str(pid), "-o", "args="],
                                    capture_output=True,
                                    text=True,
                                    timeout=1,
                                )
                                cmd_pr = (p_ps.stdout or "").strip()
                            except Exception:
                                pass
                        eh_proj = (
                            "painel-agents" in cmd_pr.lower()
                            or "kanban-agents" in cmd_pr.lower()
                            or str(projeto_dir).lower() in cmd_pr.lower()
                            or projeto_dir.name.lower() in cmd_pr.lower()
                        )
                        servico = f"Servidor ({nome_pr})" if eh_proj else nome_pr
                        portas_detectadas[porta] = {
                            "porta": porta,
                            "endereco": end,
                            "pid": pid,
                            "processo": nome_pr,
                            "servico": servico,
                            "escopo": "projeto" if eh_proj else "externo",
                            "url": f"http://localhost:{porta}" if eh_proj else None,
                            "status": "Ativo no Projeto" if eh_proj else "Porta Externa Ocupada",
                        }
            except Exception:
                pass

    lista_ordenada = sorted(
        portas_detectadas.values(),
        key=lambda x: (
            0 if x.get("escopo") == "projeto" else (1 if x.get("escopo") == "outro_projeto" else 2),
            str(x.get("workspace") or "").lower(),
            x["porta"],
        ),
    )
    cache["lido_em"] = agora
    cache["lista"] = lista_ordenada

    # Persiste o mapa de portas no projeto (.maestri/ports.json e docs/ports.md)
    salvar_mapa_portas_projeto(projeto_dir, porta_painel, lista_ordenada)
    return lista_ordenada


def salvar_mapa_portas_projeto(projeto_dir, porta_painel, lista_portas):
    """Salva o registro de portas em .maestri/ports.json e docs/ports.md para você e a Minerva consultarem."""
    if not projeto_dir or not projeto_dir.exists():
        return

    agora_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rt_proj = _ler_runtime_projeto(projeto_dir)
    em_maestri_ports = (
        rt_proj.get("host") == "maestri"
        or bool(os.environ.get("MAESTRI_PIPE"))
        or (projeto_dir / ".maestri" / "roles").is_dir()
    )
    ports_path = (projeto_dir / ".maestri" / "ports.json") if em_maestri_ports else (projeto_dir / ".agents" / "ports.json")
    existente = {}
    for cand_pf in (ports_path, projeto_dir / ".agents" / "ports.json", projeto_dir / ".maestri" / "ports.json"):
        if cand_pf.exists():
            try:
                existente = json.loads(cand_pf.read_text(encoding="utf-8-sig", errors="ignore"))
                break
            except Exception:
                existente = {}

    porta_kanban = ESTADO_GLOBAL.get("porta_kanban") or existente.get("kanban_porta") or (existente.get("kanban") or {}).get("porta")
    payload_ports = {
        **existente,
        "projeto": projeto_dir.name,
        "atualizado_em": agora_str,
        "painel_porta": porta_painel,
        "painel_url": f"http://localhost:{porta_painel}/",
        "portas_ativas": lista_portas,
    }
    if porta_kanban:
        payload_ports["kanban_porta"] = porta_kanban
        payload_ports["kanban_url"] = f"http://localhost:{porta_kanban}/"

    try:
        ports_path.parent.mkdir(parents=True, exist_ok=True)
        comum.gravar_atomico(
            ports_path,
            json.dumps(payload_ports, ensure_ascii=False, indent=2),
        )
    except Exception:
        pass

    pasta_docs = projeto_dir / "docs"
    if pasta_docs.exists():
        linhas_md = [
            f"# 🔌 Mapa de Portas Ativas — `{projeto_dir.name}`",
            "",
            f"> **Atualizado automaticamente pelo Painel de Agentes em:** `{agora_str}`  ",
            f"> **Regra Anti-Colisão:** Antes de subir qualquer servidor local (API, Front-end, Testes), verifique esta tabela ou `{ports_path.relative_to(projeto_dir).as_posix()}`. Se uma porta estiver ocupada por aplicação externa, o sistema salta automaticamente para a próxima porta livre.",
            "",
            "## 1. Serviços do Projeto",
            "",
            "| Porta | Serviço | URL Local | PID | Endereço | Status |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
        for p in lista_portas:
            if p["escopo"] == "projeto":
                url_md = f"[`http://localhost:{p['porta']}`](http://localhost:{p['porta']})"
                linhas_md.append(
                    f"| **`{p['porta']}`** | {p['servico']} | {url_md} | `{p['pid']}` | `{p['endereco']}` | ✅ {p['status']} |"
                )

        externas = [p for p in lista_portas if p["escopo"] != "projeto"]
        linhas_md.extend([
            "",
            "## 2. Portas Ocupadas por Aplicações Externas na Máquina (Bloqueadas p/ Evitar Colisão)",
            "",
            "| Porta | Processo / Aplicação | PID | Endereço | Ação do Anti-Colisão |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ])
        if externas:
            for p in externas:
                linhas_md.append(
                    f"| **`{p['porta']}`** | `{p['servico']}` (`{p['processo']}`) | `{p['pid']}` | `{p['endereco']}` | 🛡️ Ignorada automaticamente pelo projeto |"
                )
        else:
            linhas_md.append("| — | Nenhuma porta externa concorrente na faixa 3000–9999 | — | — | — |")

        try:
            comum.gravar_atomico(pasta_docs / "ports.md", "\n".join(linhas_md) + "\n")
        except Exception:
            pass


def _decodificar_email_jwt(token):
    """Extrai o claim 'email' de um JWT sem expor o token."""
    if not token or "." not in token:
        return None
    try:
        partes = token.split(".")
        if len(partes) < 2:
            return None
        payload_b64 = partes[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        dados = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8", errors="ignore"))
        email = dados.get("email")
        return email.strip().lower() if isinstance(email, str) and "@" in email else None
    except Exception:
        return None


def _proximo_reset_5h(agora_epoch, restante_segundos=None):
    """Calcula um timestamp de renovação de janela de 5h para a régua de tempo do card."""
    if restante_segundos:
        return int(agora_epoch + restante_segundos)
    janela = 5 * 3600
    decorrido = int(agora_epoch) % janela
    if decorrido < 900:
        decorrido = 5400
    return int(agora_epoch + (janela - decorrido))


def _proximo_reset_semanal(agora_epoch):
    """Calcula a próxima segunda-feira às 09:00 locais para a régua semanal."""
    dt = datetime.fromtimestamp(agora_epoch)
    dias_ate_segunda = (7 - dt.weekday()) % 7
    if dias_ate_segunda == 0 and dt.hour >= 9:
        dias_ate_segunda = 7
    prox = (dt + timedelta(days=dias_ate_segunda)).replace(hour=9, minute=0, second=0, microsecond=0)
    return int(prox.timestamp())


_CACHE_MODELOS_CLI = {"ts": 0.0, "ts_codex": 0.0, "agy_familias": [], "codex_modelos": []}


def _listar_modelos_codex_cache(home: Path) -> list:
    """Lista dinamicamente os modelos disponíveis na conta Codex via `codex app-server --stdio` (cache 5 min)."""
    agora = time.time()
    if _CACHE_MODELOS_CLI["codex_modelos"] and (agora - _CACHE_MODELOS_CLI.get("ts_codex", 0.0) < 300):
        return _CACHE_MODELOS_CLI["codex_modelos"]

    codex_bin = shutil.which("codex.exe") or shutil.which("codex")
    if not codex_bin or not (home / ".codex" / "auth.json").exists():
        return ["gpt-6-luna", "gpt-5.6-terra", "gpt-5.6-luna"]

    cache_dir = home / ".minerva" / ".cache" / "codex-usage"
    cache_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["CODEX_SQLITE_HOME"] = str(cache_dir)
    modelos = []
    p = None
    try:
        p = subprocess.Popen(
            [codex_bin, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="ignore",
            env=env,
        )
        p.stdin.write(json.dumps({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "painel", "title": "Painel", "version": "1"}}}) + "\n")
        p.stdin.flush()
        deadline = time.time() + 4.0
        while time.time() < deadline:
            line = p.stdout.readline()
            if not line or (line.strip().startswith("{") and json.loads(line).get("id") == 1):
                break
        p.stdin.write(json.dumps({"method": "initialized"}) + "\n")
        p.stdin.write(json.dumps({"id": 3, "method": "model/list", "params": {}}) + "\n")
        p.stdin.flush()
        while time.time() < deadline:
            line = p.stdout.readline()
            if not line:
                break
            if line.strip().startswith("{"):
                msg = json.loads(line)
                if msg.get("id") == 3 and "result" in msg:
                    for m in (msg["result"].get("data") or []):
                        if not m.get("hidden") and m.get("id"):
                            modelos.append(str(m["id"]))
                    break
    except Exception:
        pass
    finally:
        if p is not None:
            try:
                if p.stdin:
                    p.stdin.close()
                p.terminate()
                p.wait(timeout=1)
            except Exception:
                pass

    if not modelos:
        modelos = ["gpt-6-luna", "gpt-5.6-terra", "gpt-5.6-luna"]
    _CACHE_MODELOS_CLI["codex_modelos"] = modelos
    _CACHE_MODELOS_CLI["ts_codex"] = agora
    return modelos


def _status_provedor_maestri(home: Path, provider_id: str) -> dict:
    """Retorna o bloco do provedor em ~/.maestri/usage/providers/.status.json se existir."""
    st_file = home / ".maestri" / "usage" / "providers" / ".status.json"
    if st_file.exists():
        try:
            st = json.loads(st_file.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff"))
            for prov in st.get("providers", []):
                if prov.get("id") == provider_id:
                    return prov
        except Exception:
            pass
    return {}


def _parse_iso_epoch(val, fallback):
    if not val:
        return fallback
    if isinstance(val, (int, float)):
        return int(val)
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return int(dt.timestamp())
    except Exception:
        return fallback


def _provedor_desativado_no_maestri(home: Path, provider_id: str) -> bool:
    """
    Retorna True SOMENTE se o Maestri existir neste PC e o usuário tiver desativado
    explicitamente aquele provedor nas configurações do Maestri.
    Fora do Maestri (PC sem ~/.maestri), retorna False (painel 100% independente).
    """
    maestri_dir = home / ".maestri"
    if not maestri_dir.exists():
        return False

    # 1. Verifica ~/.maestri/usage/providers/.status.json (enabled: false)
    st_file = maestri_dir / "usage" / "providers" / ".status.json"
    if st_file.exists():
        try:
            st = json.loads(st_file.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff"))
            for prov in st.get("providers", []):
                if prov.get("id") == provider_id and prov.get("enabled") is False:
                    return True
        except Exception:
            pass

    # 2. Verifica ~/.maestri/preferences.json (agentPresets[].isActive == false)
    pref_file = maestri_dir / "preferences.json"
    type_map = {"claude": "claude_code", "codex": "codex", "antigravity": "antigravity_cli"}
    target_type = type_map.get(provider_id)
    if target_type and pref_file.exists():
        try:
            pref = json.loads(pref_file.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff"))
            presets = (pref.get("payload") or {}).get("agentPresets") or []
            matched = [p for p in presets if p.get("agentType") == target_type]
            if matched and all(p.get("isActive") is False for p in matched):
                return True
        except Exception:
            pass

    return False


def _listar_modelos_agy_cache(home: Path) -> list:
    """Lista dinamicamente todas as famílias de modelos disponíveis na conta Antigravity via `agy models` (cache 5 min)."""
    agora = time.time()
    if _CACHE_MODELOS_CLI["agy_familias"] and (agora - _CACHE_MODELOS_CLI["ts"] < 300):
        return _CACHE_MODELOS_CLI["agy_familias"]

    agy_bin = shutil.which("agy.exe") or shutil.which("agy")
    for cand in [
        home / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
        home / ".local" / "bin" / "agy",
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
    ]:
        if not agy_bin and cand.exists():
            agy_bin = str(cand)
    if not agy_bin:
        return []

    familias = []
    vistos = set()
    try:
        proc = subprocess.run(
            [agy_bin, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=6,
        )
        for linha in proc.stdout.splitlines():
            if "\t" not in linha:
                continue
            slug, label = linha.split("\t", 1)
            label_base = re.sub(r"\s*\((Low|Medium|High|XHigh|Max|Argon)\)\s*$", "", label.strip(), flags=re.I).strip()
            if not label_base or label_base.lower().startswith("orchestrator"):
                continue
            chave = label_base.lower()
            if chave not in vistos:
                vistos.add(chave)
                familias.append({"nome": label_base, "slug": slug.strip().lower()})
    except Exception:
        pass

    if familias:
        _CACHE_MODELOS_CLI["agy_familias"] = familias
        _CACHE_MODELOS_CLI["ts"] = agora
    return familias


def _ler_cotas_reais_agy(home: Path) -> dict:
    """Lê cotas reais do Antigravity em live_quota.json (CLI direto) ou .maestri/.status.json."""
    res = {"meters": {}, "origem": "cli", "lido_em": None}
    live_file = home / ".gemini" / "antigravity-cli" / "live_quota.json"
    if live_file.exists():
        try:
            doc = json.loads(live_file.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff"))
            agy = doc.get("agy") or {}
            for m in agy.get("meters", []):
                m_name = str(m.get("label") or m.get("id") or "")
                wins = {}
                for w in m.get("windows", []):
                    w_key = str(w.get("window") or w.get("id") or "").lower()
                    used = w.get("usedPercent")
                    if used is None and w.get("remainingPercent") is not None:
                        used = round(max(0.0, 100.0 - float(w["remainingPercent"])), 1)
                    if used is not None:
                        wins[w_key] = {"usado_pct": round(float(used), 1), "resetsAt": w.get("resetsAt")}
                if wins:
                    res["meters"][m_name.lower()] = {"label": m_name, "windows": wins}
            if res["meters"]:
                res["origem"] = "cli"
                res["lido_em"] = int(live_file.stat().st_mtime)
                return res
        except Exception:
            pass
    return res


def _ler_runtime_projeto(projeto_dir: Path) -> dict:
    """Lê .agents/runtime.json do projeto para saber se o host é Maestri ou IDE/CLI standalone."""
    if not projeto_dir:
        return {}
    rt_file = Path(projeto_dir) / ".agents" / "runtime.json"
    if rt_file.is_file():
        try:
            return json.loads(rt_file.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            pass
    return {}


def descobrir_contas_local(leituras, agora_epoch, em_maestri: bool = True, host_id: str = "maestri"):
    """Descobre contas conectadas no ambiente (Antigravity, Codex e Claude Code) e monta dados['contas']."""
    home = Path.home()
    lista_contas = []

    # 1. Antigravity / Google AI Pro
    agy_desativado = _provedor_desativado_no_maestri(home, "antigravity") or (
        not em_maestri and host_id in ("orca-codex", "codex-cli", "orca-claude", "claude-cli")
    )
    agy_email = None
    agy_modelo = None
    agy_esforco = "medium"
    agy_log_dir = home / ".gemini" / "antigravity-cli" / "log"
    if agy_log_dir.exists():
        logs = sorted(agy_log_dir.glob("cli-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:4]
        for arq in logs:
            try:
                txt = arq.read_text(encoding="utf-8", errors="ignore")
                if not agy_email:
                    m_em = re.findall(r"authenticated successfully as (\S+)", txt)
                    if m_em:
                        agy_email = m_em[-1].strip().lower()
                m_mod = re.findall(r'Propagating selected model override to backend: label="([^"]+)"', txt)
                if m_mod:
                    ultimo_mod = m_mod[-1].strip()
                    m_ef = re.search(r"\((Low|Medium|High|Xhigh|Max)\)$", ultimo_mod, re.I)
                    if m_ef:
                        agy_modelo = ultimo_mod[:m_ef.start()].strip()
                        agy_esforco = m_ef.group(1).lower()
                    else:
                        agy_modelo = ultimo_mod
                if agy_email:
                    break
            except OSError:
                continue

    agentes_agy = [a["nome"] for a in leituras if a.get("ferramenta") == "agy"]
    agy_reais = _ler_cotas_reais_agy(home)
    agy_familias = _listar_modelos_agy_cache(home)

    if not agy_modelo:
        agy_modelo = agy_familias[0]["nome"] if agy_familias else "Gemini 4 Argon"

    # Cotas reais de live_quota.json (sem valores fixos antigos 13%/15%)
    meters_agy = agy_reais.get("meters") or {}
    gem_meter = meters_agy.get("gemini models") or {}
    gem_5h = (gem_meter.get("windows") or {}).get("5h") or {}
    gem_sem = (gem_meter.get("windows") or {}).get("weekly") or {}
    argon_meter = meters_agy.get("gemini 4 argon") or {}
    argon_sem = (argon_meter.get("windows") or {}).get("weekly") or {}
    claude_3p_meter = meters_agy.get("claude and gpt models") or {}
    claude_3p_5h = (claude_3p_meter.get("windows") or {}).get("5h") or {}
    claude_3p_sem = (claude_3p_meter.get("windows") or {}).get("weekly") or {}

    gem_5h_pct = gem_5h.get("usado_pct", 0.0)
    gem_sem_pct = gem_sem.get("usado_pct", 0.0)
    renova_5h = _parse_iso_epoch(gem_5h.get("resetsAt"), _proximo_reset_5h(agora_epoch, 3.5 * 3600))
    renova_sem = _parse_iso_epoch(gem_sem.get("resetsAt"), _proximo_reset_semanal(agora_epoch))
    agy_lido_em = agy_reais.get("lido_em") or agora_epoch

    c3p_5h_pct = claude_3p_5h.get("usado_pct", 0.0)
    c3p_sem_pct = claude_3p_sem.get("usado_pct", 0.0)
    renova_3p_5h = _parse_iso_epoch(claude_3p_5h.get("resetsAt"), renova_5h)
    renova_3p_sem = _parse_iso_epoch(claude_3p_sem.get("resetsAt"), renova_sem)

    argon_sem_pct = argon_sem.get("usado_pct", gem_sem_pct)
    renova_argon_sem = _parse_iso_epoch(argon_sem.get("resetsAt"), renova_sem)

    for a in leituras:
        if a.get("ferramenta") == "agy":
            mod_a = (a.get("modelo") or "").lower()
            eh_3p = "claude" in mod_a or "sonnet" in mod_a or "opus" in mod_a or "gpt" in mod_a
            if not eh_3p:
                if not gem_5h and isinstance(a.get("sessao_5h_pct"), (int, float)):
                    gem_5h_pct = a["sessao_5h_pct"]
                if not gem_sem and isinstance(a.get("semanal_pct"), (int, float)):
                    gem_sem_pct = a["semanal_pct"]
            else:
                if not claude_3p_5h and isinstance(a.get("sessao_5h_pct"), (int, float)):
                    c3p_5h_pct = a["sessao_5h_pct"]
                if not claude_3p_sem and isinstance(a.get("semanal_pct"), (int, float)):
                    c3p_sem_pct = a["semanal_pct"]

    # Monta a seção "Modelos na Conta" com as cotas reais de cada pool (sem contaminar um pool com outro)
    outros_modelos_agy = []
    for fam in agy_familias:
        nome_f = fam["nome"]
        fl = nome_f.lower()
        if "argon" in fl and argon_sem:
            pct_f = argon_sem_pct
            pool_f = "Argon · Semana"
        elif "claude" in fl or "gpt" in fl:
            pct_f = c3p_5h_pct
            pool_f = f"Pool 3P · 5h ({c3p_sem_pct}% sem)"
        else:
            pct_f = gem_5h_pct
            pool_f = f"Pool Gemini · 5h ({gem_sem_pct}% sem)"
        outros_modelos_agy.append({"nome": nome_f, "usado_pct": pct_f, "pool": pool_f})

    if not outros_modelos_agy:
        outros_modelos_agy = [
            {"nome": "Pool Gemini (Hydrogen/Neon/Flash)", "usado_pct": gem_5h_pct, "pool": f"5h ({gem_sem_pct}% sem)"},
            {"nome": "Pool Claude / GPT (3P)", "usado_pct": c3p_5h_pct, "pool": f"5h ({c3p_sem_pct}% sem)"},
            {"nome": "Gemini 4 Argon", "usado_pct": argon_sem_pct, "pool": "Semana"},
        ]

    barras_geral_agy = [
        {
            "grupo": "Pool Gemini",
            "tipo": "5h",
            "rotulo": "Pool Gemini · 5 horas",
            "usado_pct": gem_5h_pct,
            "renova_epoch": renova_5h,
            "janela_min": 300,
            "origem": "cli",
            "lido_em_epoch": agy_lido_em,
            "como_soube": "cli",
            "membros": ["Pool Gemini", "Pool 3P"],
        },
        {
            "grupo": "Pool Gemini",
            "tipo": "semana",
            "rotulo": "Pool Gemini · Semana",
            "usado_pct": gem_sem_pct,
            "renova_epoch": renova_sem,
            "janela_min": 10080,
            "origem": "cli",
            "lido_em_epoch": agy_lido_em,
            "como_soube": "cli",
        },
    ]

    resumo_geral_agy = f"Pool Gemini: {gem_5h_pct}% (5h) · {gem_sem_pct}% (sem)  │  Pool 3P (Claude/GPT): {c3p_5h_pct}% (5h) · {c3p_sem_pct}% (sem)"
    visoes_agy = [
        {
            "id": "geral",
            "rotulo": "Geral",
            "modelo": "Visão Geral · Pools",
            "esforco": "",
            "ativo": True,
            "resumo": resumo_geral_agy,
            "barras": barras_geral_agy,
        }
    ]

    # Agrupa quais terminais ativos estão usando cada família de modelo nesta conta
    terminais_por_familia = {}
    for a in leituras:
        if a.get("ferramenta") != "agy":
            continue
        nome_t = a["nome"]
        mod_t = (a.get("modelo") or "").lower()
        ctx_t = f" (Ctx {a['contexto_pct']}%)" if isinstance(a.get("contexto_pct"), (int, float)) else ""
        if "hydrogen" in mod_t:
            chave_fam = "hydrogen"
        elif "argon" in mod_t:
            chave_fam = "argon"
        elif "neon" in mod_t:
            chave_fam = "neon"
        elif "flash" in mod_t:
            chave_fam = "flash"
        elif "sonnet" in mod_t:
            chave_fam = "sonnet"
        elif "opus" in mod_t:
            chave_fam = "opus"
        elif "gpt" in mod_t:
            chave_fam = "gpt"
        else:
            chave_fam = mod_t
        terminais_por_familia.setdefault(chave_fam, []).append(f"{nome_t}{ctx_t}")

    catalogo_modelos_agy = [f["nome"] for f in agy_familias] if agy_familias else [
        "Gemini 4 Hydrogen",
        "Gemini 4 Argon",
        "Gemini 4 Neon",
        "Gemini 3.8 Flash",
        "Claude Sonnet 5.5",
        "Claude Opus 5.5",
        "GPT-OSS 120B",
    ]

    for nome_mod in catalogo_modelos_agy:
        ml = nome_mod.lower()
        eh_3p = "claude" in ml or "sonnet" in ml or "opus" in ml or "gpt" in ml
        eh_argon = "argon" in ml

        u_5h = c3p_5h_pct if eh_3p else gem_5h_pct
        u_sem = c3p_sem_pct if eh_3p else (argon_sem_pct if eh_argon else gem_sem_pct)
        r_5h = renova_3p_5h if eh_3p else renova_5h
        r_sem = renova_3p_sem if eh_3p else (renova_argon_sem if eh_argon else renova_sem)
        nome_pool = "Pool 3P (Claude/GPT)" if eh_3p else ("Pool Argon / Gemini" if eh_argon else "Pool Gemini")

        usando = []
        for k_fam, lista_t in terminais_por_familia.items():
            if k_fam and k_fam in ml:
                usando.extend(lista_t)

        rotulo_curto = (
            nome_mod.replace("Gemini 4 ", "G4 ")
            .replace("Gemini 3.8 ", "G3.8 ")
            .replace("Claude ", "")
            .replace(" 5.5", "")
        )
        resumo_mod = f"{nome_pool}  │  " + (f"Em uso: {', '.join(usando)}" if usando else "Livre (nenhum terminal usando)")

        visoes_agy.append({
            "id": f"mod:{nome_mod}",
            "rotulo": rotulo_curto,
            "rotulo_completo": nome_mod,
            "modelo": nome_mod,
            "esforco": "",
            "ativo": bool(usando),
            "resumo": resumo_mod,
            "barras": [
                {
                    "grupo": nome_mod,
                    "tipo": "5h",
                    "rotulo": f"{nome_mod} · 5 horas",
                    "usado_pct": u_5h,
                    "renova_epoch": r_5h,
                    "janela_min": 300,
                    "origem": "cli",
                    "lido_em_epoch": agy_lido_em,
                    "como_soube": "cli",
                    "membros": [nome_mod],
                },
                {
                    "grupo": nome_mod,
                    "tipo": "semana",
                    "rotulo": f"{nome_mod} · Semana",
                    "usado_pct": u_sem,
                    "renova_epoch": r_sem,
                    "janela_min": 10080,
                    "origem": "cli",
                    "lido_em_epoch": agy_lido_em,
                    "como_soube": "cli",
                },
            ],
        })

    agy_autenticado = bool(agy_email or meters_agy or agy_familias or agentes_agy)
    if agy_autenticado and not agy_desativado:
        lista_contas.append({
            "id": f"antigravity:{agy_email or 'local'}",
            "ferramenta": "agy",
            "ferramenta_nome": "Antigravity",
            "titulo": "Google AI Pro",
            "email": agy_email or "conta@local",
            "plano": "Google AI Pro",
            "agentes": agentes_agy or ["Minerva"],
            "terminais": agentes_agy or ["Minerva"],
            "modelo": "Visão Geral · Pools",
            "esforco": "",
            "resumo_geral": resumo_geral_agy,
            "visoes": visoes_agy,
            "situacao": "ok",
            "consultando": False,
            "intervalo_s": 300,
            "lido_em_epoch": agy_lido_em,
            "erro": None,
            "erro_detalhe": None,
            "modelos_cota": outros_modelos_agy,
            "barras": barras_geral_agy,
        })

    # 2. OpenAI Codex CLI (oculta automaticamente em modo nativo Antigravity App / Claude-only)
    codex_desativado = _provedor_desativado_no_maestri(home, "codex") or (
        not em_maestri and host_id in ("antigravity-app", "orca-claude", "claude-cli")
    )
    codex_dir = home / ".codex"
    codex_auth = codex_dir / "auth.json"
    codex_email = None
    codex_modelo = "gpt-6-luna"
    codex_esforco = "medium"
    codex_plano = "Plus / Pro"
    codex_5h_pct = 0.0
    codex_sem_pct = 0.0
    codex_renova_5h = _proximo_reset_5h(agora_epoch, 4.2 * 3600)
    codex_renova_sem = _proximo_reset_semanal(agora_epoch)
    codex_lido_em = agora_epoch

    if codex_auth.exists():
        try:
            d_auth = json.loads(codex_auth.read_text(encoding="utf-8", errors="ignore"))
            codex_email = _decodificar_email_jwt((d_auth.get("tokens") or {}).get("id_token"))
        except Exception:
            pass

    sess_dir = codex_dir / "sessions"
    if sess_dir.exists():
        sessoes = sorted(sess_dir.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
        for s_path in sessoes:
            try:
                for linha in s_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    ev = json.loads(linha)
                    pl = ev.get("payload") or {}
                    if ev.get("type") == "turn_context" and pl.get("model"):
                        m_val = pl["model"]
                        if not str(m_val).startswith("codex-auto-"):
                            codex_modelo = m_val
                        if pl.get("effort") or pl.get("reasoning_effort"):
                            codex_esforco = pl.get("effort") or pl.get("reasoning_effort")
                    elif ev.get("type") == "event_msg" and pl.get("type") == "token_count":
                        rl = pl.get("rate_limits") or {}
                        if rl.get("plan_type"):
                            codex_plano = str(rl["plan_type"]).capitalize()
                        prim = rl.get("primary") or {}
                        sec = rl.get("secondary") or {}
                        if isinstance(prim.get("used_percent"), (int, float)):
                            codex_5h_pct = float(prim["used_percent"])
                        if isinstance(sec.get("used_percent"), (int, float)):
                            codex_sem_pct = float(sec["used_percent"])
                        else:
                            codex_sem_pct = round(min(100.0, codex_5h_pct), 1)
                break
            except Exception:
                continue

    agentes_codex = [a["nome"] for a in leituras if a.get("ferramenta") == "codex"]
    for a in leituras:
        if a.get("ferramenta") == "codex":
            if isinstance(a.get("sessao_5h_pct"), (int, float)):
                codex_5h_pct = a["sessao_5h_pct"]
            if isinstance(a.get("semanal_pct"), (int, float)):
                codex_sem_pct = a["semanal_pct"]
            if a.get("modelo"):
                codex_modelo = a["modelo"]

    # Complementa com dados ao vivo do Maestri (.status.json) caso os logs de sessão estejam vazios
    st_codex = _status_provedor_maestri(home, "codex")
    if st_codex.get("plan"):
        codex_plano = str(st_codex["plan"]).capitalize()
    for meter in (st_codex.get("meters") or []):
        for w in (meter.get("windows") or []):
            u_val = w.get("usedPercent")
            if isinstance(u_val, (int, float)):
                if codex_5h_pct == 0.0:
                    codex_5h_pct = round(float(u_val), 1)
                if codex_sem_pct == 0.0:
                    codex_sem_pct = round(float(u_val), 1)
            if w.get("resetsAt"):
                codex_renova_sem = _parse_iso_epoch(w.get("resetsAt"), codex_renova_sem)

    if (codex_auth.exists() or agentes_codex) and not codex_desativado:
        catalogo_codex = _listar_modelos_codex_cache(home)
        outros_codex = [
            {"nome": m, "usado_pct": codex_5h_pct, "pool": "Pool Codex"}
            for m in catalogo_codex
        ]
        barras_geral_codex = [
            {
                "grupo": "Pool Codex",
                "tipo": "5h",
                "rotulo": "Pool Codex · 5 horas",
                "usado_pct": codex_5h_pct,
                "renova_epoch": codex_renova_5h,
                "janela_min": 300,
                "origem": "cli",
                "lido_em_epoch": codex_lido_em,
                "membros": catalogo_codex,
            },
            {
                "grupo": "Pool Codex",
                "tipo": "semana",
                "rotulo": "Pool Codex · Semana / Mensal",
                "usado_pct": codex_sem_pct,
                "renova_epoch": codex_renova_sem,
                "janela_min": 10080,
                "origem": "cli",
                "lido_em_epoch": codex_lido_em,
            },
        ]
        resumo_geral_codex = f"Pool Codex: {codex_5h_pct}% (5h) · {codex_sem_pct}% (sem)  │  Modelo padrão: {codex_modelo}"
        visoes_codex = [
            {
                "id": "geral",
                "rotulo": "Geral",
                "modelo": "Visão Geral · Codex",
                "esforco": "",
                "ativo": True,
                "resumo": resumo_geral_codex,
                "barras": barras_geral_codex,
            }
        ]
        for m_codex in catalogo_codex:
            usando_c = []
            for a in leituras:
                if a.get("ferramenta") == "codex" and (a.get("modelo") or codex_modelo).lower() == m_codex.lower():
                    ctx_c = f" (Ctx {a['contexto_pct']}%)" if isinstance(a.get("contexto_pct"), (int, float)) else ""
                    usando_c.append(f"{a['nome']}{ctx_c}")
            visoes_codex.append({
                "id": f"mod:{m_codex}",
                "rotulo": m_codex,
                "rotulo_completo": m_codex,
                "modelo": m_codex,
                "esforco": codex_esforco,
                "ativo": bool(usando_c),
                "resumo": f"Pool Codex  │  " + (f"Em uso: {', '.join(usando_c)}" if usando_c else "Livre (nenhum terminal usando)"),
                "barras": [
                    {
                        "grupo": m_codex,
                        "tipo": "5h",
                        "rotulo": f"{m_codex} · 5 horas",
                        "usado_pct": codex_5h_pct,
                        "renova_epoch": codex_renova_5h,
                        "janela_min": 300,
                        "origem": "cli",
                        "lido_em_epoch": codex_lido_em,
                        "membros": [m_codex],
                    },
                    {
                        "grupo": m_codex,
                        "tipo": "semana",
                        "rotulo": f"{m_codex} · Semana / Mensal",
                        "usado_pct": codex_sem_pct,
                        "renova_epoch": codex_renova_sem,
                        "janela_min": 10080,
                        "origem": "cli",
                        "lido_em_epoch": codex_lido_em,
                    },
                ],
            })

        lista_contas.append({
            "id": f"codex:{codex_email or 'local'}",
            "ferramenta": "codex",
            "ferramenta_nome": "Codex",
            "titulo": f"Codex ({codex_plano})",
            "email": codex_email or agy_email or "conta@local",
            "plano": codex_plano,
            "agentes": agentes_codex or (["Disponível p/ Back-End & QA"] if em_maestri else ["CLI autenticado no PC"]),
            "terminais": agentes_codex or (["Pronto no Workspace"] if em_maestri else ["Modo Nativo (IDE / CLI)"]),
            "modelo": "Visão Geral · Codex",
            "esforco": "",
            "resumo_geral": resumo_geral_codex,
            "visoes": visoes_codex,
            "situacao": "ok",
            "consultando": False,
            "intervalo_s": 300,
            "lido_em_epoch": codex_lido_em,
            "erro": None,
            "erro_detalhe": None,
            "modelos_cota": outros_codex,
            "barras": barras_geral_codex,
        })

    # 3. Claude Code CLI (só exibe se autenticado e aplicável ao host ativo)
    claude_desativado = _provedor_desativado_no_maestri(home, "claude") or (
        not em_maestri and host_id in ("antigravity-app", "orca-codex", "codex-cli")
    )
    claude_cfg = home / ".claude.json"
    claude_cred = home / ".claude" / ".credentials.json"
    agentes_claude = [a["nome"] for a in leituras if a.get("ferramenta") == "claude"]
    claude_email = None
    claude_seat_tier = None
    claude_modelo = "claude-sonnet-4-6"
    claude_esforco = "medium"
    claude_5h_pct = 0.0
    claude_sem_pct = 0.0

    if claude_cfg.exists():
        try:
            d_cl = json.loads(claude_cfg.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff"))
            oauth = d_cl.get("oauthAccount") or {}
            claude_seat_tier = oauth.get("seatTier")
            if oauth.get("emailAddress"):
                claude_email = oauth["emailAddress"].strip().lower()
        except Exception:
            pass

    st_claude = _status_provedor_maestri(home, "claude")
    claude_tem_medidor_maestri = bool(st_claude.get("limitsApply") or st_claude.get("meters"))
    claude_autenticado_real = bool(
        agentes_claude
        or claude_tem_medidor_maestri
        or (claude_email and claude_seat_tier and claude_cred.exists())
    )

    for a in leituras:
        if a.get("ferramenta") == "claude":
            if isinstance(a.get("sessao_5h_pct"), (int, float)):
                claude_5h_pct = a["sessao_5h_pct"]
            if isinstance(a.get("semanal_pct"), (int, float)):
                claude_sem_pct = a["semanal_pct"]
            if a.get("modelo"):
                claude_modelo = a["modelo"]

    if claude_autenticado_real and not claude_desativado:
        outros_claude = [
            {"nome": m, "usado_pct": claude_sem_pct, "pool": "Semana"}
            for m in ["claude-sonnet-4-6", "claude-opus-4-6", "claude-haiku-4-5"]
            if m.lower() != (claude_modelo or "").lower()
        ]
        lista_contas.append({
            "id": f"claude:{claude_email or 'local'}",
            "ferramenta": "claude",
            "ferramenta_nome": "Claude Code",
            "titulo": "Claude Code",
            "email": claude_email or "conta@local",
            "plano": "Claude Code",
            "agentes": agentes_claude or (["Disponível p/ Review & UI"] if em_maestri else ["CLI autenticado no PC"]),
            "terminais": agentes_claude or (["Pronto no Workspace"] if em_maestri else ["Modo Nativo (IDE / CLI)"]),
            "modelo": claude_modelo,
            "esforco": claude_esforco,
            "situacao": "ok",
            "consultando": False,
            "intervalo_s": 300,
            "lido_em_epoch": agora_epoch,
            "erro": None,
            "erro_detalhe": None,
            "modelos_cota": outros_claude,
            "barras": [
                {
                    "grupo": claude_modelo,
                    "tipo": "5h",
                    "rotulo": f"{claude_modelo} · 5 horas",
                    "usado_pct": claude_5h_pct,
                    "renova_epoch": _proximo_reset_5h(agora_epoch, 4.8 * 3600),
                    "janela_min": 300,
                    "origem": "cli",
                    "lido_em_epoch": agora_epoch,
                    "membros": [claude_modelo],
                },
                {
                    "grupo": claude_modelo,
                    "tipo": "semana",
                    "rotulo": f"{claude_modelo} · Semana",
                    "usado_pct": claude_sem_pct,
                    "renova_epoch": _proximo_reset_semanal(agora_epoch),
                    "janela_min": 10080,
                    "origem": "cli",
                    "lido_em_epoch": agora_epoch,
                },
            ],
        })

    return {
        "consultadas": True,
        "erro": None,
        "intervalos_s": {"codex": 300, "claude": 300, "antigravity": 1200},
        "lista": lista_contas,
    }


def localizar_projeto_ativo():
    """Encontra o diretório do projeto ativo monitorado pelo Maestri/Kanban."""
    if ESTADO_GLOBAL.get("workspace_projeto"):
        p = Path(ESTADO_GLOBAL["workspace_projeto"])
        if p.exists():
            return p

    candidatos = [
        Path("S:/DEV/test-maestri"),
        Path.cwd(),
    ]
    kanban_pub = RAIZ / "publico" / "kanban.json"
    if kanban_pub.exists():
        try:
            kb = json.loads(kanban_pub.read_text(encoding="utf-8", errors="ignore"))
            ws = kb.get("workspace")
            if ws and Path(ws).exists():
                candidatos.insert(0, Path(ws))
        except Exception:
            pass

    for c in candidatos:
        if (c / ".kanban" / "board.json").exists() or (c / ".agents").exists():
            return c
    return Path("S:/DEV/test-maestri") if Path("S:/DEV/test-maestri").exists() else RAIZ


MOCK_BOARD = {
    "versao": 1,
    "titulo": "Painel de Agentes (Ambiente de Testes & Mudanças)",
    "colunas": [
        {"id": "col-backlog", "titulo": "Backlog", "cor": "#64748b"},
        {"id": "col-todo", "titulo": "A Fazer", "cor": "#38bdf8"},
        {"id": "col-progresso", "titulo": "Em Progresso", "cor": "#fbbf24"},
        {"id": "col-revisao", "titulo": "Revisão", "cor": "#a855f7"},
        {"id": "col-concluido", "titulo": "Concluído", "cor": "#22c55e"},
    ],
    "cartoes": [
        {
            "id": "card-1",
            "colunaId": "col-progresso",
            "titulo": "Orquestração do Team CODES",
            "agente": "Minerva",
            "criadoEm": "2026-11-11T19:00:00Z",
            "checklist": [
                {"texto": "Definição de papéis e modelos", "concluido": True},
                {"texto": "Aprovação do usuário na spec", "concluido": False},
            ],
        },
        {
            "id": "card-2",
            "colunaId": "col-progresso",
            "titulo": "Implementação da API e Endpoints",
            "agente": "Back-End",
            "criadoEm": "2026-11-11T19:05:00Z",
            "checklist": [
                {"texto": "Rotas de telemetria", "concluido": True},
                {"texto": "Cache HTTP e compressão", "concluido": False},
            ],
        },
        {
            "id": "card-3",
            "colunaId": "col-progresso",
            "titulo": "Redesign dos Cards 3D e Responsividade",
            "agente": "Front-End",
            "criadoEm": "2026-11-11T19:10:00Z",
            "checklist": [
                {"texto": "Efeito tilt com CSS 3D", "concluido": True},
                {"texto": "Ajuste WCAG AAA para modo escuro", "concluido": True},
            ],
        },
        {
            "id": "card-4",
            "colunaId": "col-revisao",
            "titulo": "Auditoria de Segurança e Code Review",
            "agente": "Reviewer",
            "criadoEm": "2026-11-11T18:50:00Z",
            "checklist": [
                {"texto": "Verificar OWASP Top 10 e permissões", "concluido": True},
            ],
        },
        {
            "id": "card-5",
            "colunaId": "col-concluido",
            "titulo": "Configuração da Suíte E2E Playwright",
            "agente": "QA / Test",
            "criadoEm": "2026-11-11T18:30:00Z",
            "checklist": [
                {"texto": "Testes de navegação e abas", "concluido": True},
            ],
        },
        {
            "id": "card-6",
            "colunaId": "col-todo",
            "titulo": "Telemetria de Conexão WebSocket",
            "agente": "Back-End",
            "criadoEm": "2026-11-11T19:12:00Z",
            "checklist": [
                {"texto": "Suporte a live streaming de logs", "concluido": False},
            ],
        },
    ],
}


def obter_ou_criar_board(projeto_dir):
    """Retorna o dicionário do board.json do projeto, criando a estrutura padrão se não existir."""
    if ESTADO_GLOBAL.get("modo_mock"):
        return MOCK_BOARD
    board_path = projeto_dir / ".kanban" / "board.json"
    if board_path.exists():
        try:
            return json.loads(board_path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            pass

    modelo = {
        "versao": 1,
        "workspace": str(projeto_dir),
        "titulo": f"Kanban: {projeto_dir.name}",
        "colunas": [
            {"id": "col-backlog", "titulo": "Backlog", "cor": "#64748b"},
            {"id": "col-todo", "titulo": "A Fazer", "cor": "#38bdf8"},
            {"id": "col-progresso", "titulo": "Em Progresso", "cor": "#fbbf24"},
            {"id": "col-revisao", "titulo": "Revisão", "cor": "#a855f7"},
            {"id": "col-concluido", "titulo": "Concluído", "cor": "#22c55e"},
        ],
        "cartoes": [],
    }
    try:
        board_path.parent.mkdir(parents=True, exist_ok=True)
        comum.gravar_atomico(board_path, json.dumps(modelo, ensure_ascii=False, indent=2))
    except Exception:
        pass
    return modelo


def salvar_board(projeto_dir, dados_board):
    """Salva atomicamente o board.json no projeto ativo e sincroniza com o painel isolado do projeto."""
    board_path = projeto_dir / ".kanban" / "board.json"
    board_path.parent.mkdir(parents=True, exist_ok=True)
    comum.gravar_atomico(board_path, json.dumps(dados_board, ensure_ascii=False, indent=2))
    pasta_saida = ESTADO_GLOBAL.get("pasta_saida")
    if pasta_saida:
        try:
            comum.gravar_atomico(Path(pasta_saida) / "kanban.json", json.dumps(dados_board, ensure_ascii=False, indent=2))
        except Exception:
            pass
    try:
        if ESTADO_GLOBAL.get("terminais") is not None and pasta_saida is not None:
            ciclo_coleta(ESTADO_GLOBAL["terminais"], Path(pasta_saida))
    except Exception:
        pass


def sincronizar_kanban_e_missoes(projeto_dir, leituras, quadro, agora_iso):
    """Sincroniza .kanban/board.json para o cache isolado do projeto e injeta missões/pendências no Painel."""
    board_path = projeto_dir / ".kanban" / "board.json"
    if not board_path.exists():
        return

    try:
        board = json.loads(board_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return

    pasta_saida = ESTADO_GLOBAL.get("pasta_saida")
    if pasta_saida:
        try:
            comum.gravar_atomico(
                Path(pasta_saida) / "kanban.json",
                json.dumps(board, ensure_ascii=False, indent=2),
            )
        except Exception:
            pass

    cartoes = board.get("cartoes") or []
    missoes_por_agente = {}
    pendencias_auto = []

    for c in cartoes:
        col = c.get("colunaId", "")
        if col == "col-concluido":
            continue
        agente_card = (c.get("agente") or "").strip()
        titulo = (c.get("titulo") or "").strip()
        checklist = c.get("checklist") or []
        pendentes_chk = [item.get("texto", "") for item in checklist if not item.get("concluido")]

        aguarda_usuario = col == "col-backlog"

        if agente_card:
            chave = agente_card.lower()
            prioridade_col = {"col-progresso": 3, "col-revisao": 2, "col-todo": 1}.get(col, 0)
            atual = missoes_por_agente.get(chave)
            if not atual or prioridade_col > atual["prio"]:
                situacao = "esperando" if aguarda_usuario else ("trabalhando" if col == "col-progresso" else "na fila")
                missoes_por_agente[chave] = {
                    "prio": prioridade_col,
                    "missao": {
                        "texto": titulo,
                        "situacao": situacao,
                        "esperando": "você" if aguarda_usuario else None,
                        "previsao": "Aguardando seu OK" if aguarda_usuario else "Ciclo atual",
                    },
                }

    cards_backlog = [c for c in cartoes if c.get("colunaId") == "col-backlog"]
    porta_kb = ESTADO_GLOBAL.get("porta_kanban") or 3334
    kb_url = f"http://localhost:{porta_kb}/"
    rt_sync = _ler_runtime_projeto(projeto_dir)
    host_sync = rt_sync.get("host") or "maestri"

    for reg in leituras:
        if reg.get("aviso"):
            passo_host = (
                "No Maestri, execute `maestri recruit --replace` para trocar o terminal para outro provedor com cota."
                if host_sync == "maestri"
                else "No Orca/IDE, selecione outra conta com cota livre e abra um Novo Chat neste workspace para continuar."
            )
            pendencias_auto.append({
                "id": f"cota-{reg.get('nome', 'agente')}",
                "texto": f"{reg.get('nome', 'Agente')} parou por limite de cota",
                "criada_em": agora_iso,
                "tipo": "bloqueio",
                "recomendacao": passo_host,
                "destrava": "Retomada da execução das tasks em andamento",
                "tempo": "1 min",
                "acao_url": kb_url,
                "acao_label": "Abrir Kanban",
                "passos": [
                    f"Motivo reportado: `{reg.get('aviso')}`",
                    passo_host,
                ],
                "fontes": [".kanban/board.json"],
            })
            break

    if cards_backlog:
        nomes_bl = ", ".join((c.get("id") or c.get("titulo") or "Card") for c in cards_backlog[:4])
        passo_chat = (
            "No terminal da `Minerva` no Maestri, confirme Backlog, Modelos (Tier N-1) e Skills/MCPs para iniciar."
            if host_sync == "maestri"
            else f"No chat da Minerva ({rt_sync.get('host_label') or host_sync}), responda à Confirmação Tripla para iniciar."
        )
        pendencias_auto.append({
            "id": "kb-gate-triplo",
            "texto": f"{len(cards_backlog)} task(s) no Backlog aguardando aprovação ({nomes_bl})",
            "criada_em": agora_iso,
            "tipo": "pergunta",
            "recomendacao": "Revisar o Backlog no Kanban e aprovar no chat da Minerva.",
            "destrava": "Início da execução pelo time com as tasks movidas para A Fazer / Em Progresso",
            "tempo": "1 min",
            "acao_url": kb_url,
            "acao_label": "Abrir Kanban",
            "passos": [
                "Revise os cards em `Backlog` no Kanban e o escopo em `docs/spec.md`",
                passo_chat,
            ],
            "fontes": ["docs/spec.md", ".kanban/board.json"],
        })

    global ESTADO_ANTERIOR_CARTOES
    for c in cartoes:
        cid = c.get("id")
        col = c.get("colunaId")
        titulo = c.get("titulo", "Tarefa")
        agente = c.get("agente", "Equipe")
        if cid and cid in ESTADO_ANTERIOR_CARTOES:
            col_antiga = ESTADO_ANTERIOR_CARTOES[cid]
            if col != col_antiga:
                if col == "col-concluido":
                    registrar_log(projeto_dir, agente or "Equipe", f"Concluiu a tarefa: {titulo}", detalhe=f"Movido de {col_antiga} para Concluído", tipo="sucesso")
                elif col == "col-progresso":
                    registrar_log(projeto_dir, agente or "Equipe", f"Iniciou a tarefa: {titulo}", detalhe="Em execução pelo especialista", tipo="tarefa")
                elif col == "col-revisao":
                    registrar_log(projeto_dir, "Reviewer", f"Enviou para revisão: {titulo}", detalhe="Aguardando validação do Reviewer", tipo="aviso")
        ESTADO_ANTERIOR_CARTOES[cid] = col

    for reg in leituras:
        nome_l = reg["nome"].lower()
        if not reg.get("missao"):
            if nome_l in quadro.get("missoes", {}):
                reg["missao"] = quadro["missoes"][nome_l]
            elif nome_l in missoes_por_agente:
                reg["missao"] = missoes_por_agente[nome_l]["missao"]
            else:
                for k, v in missoes_por_agente.items():
                    if k in nome_l or nome_l in k:
                        reg["missao"] = v["missao"]
                        break

        # Fallback amigável: nunca deixa a coluna de Missão vazia com traço
        if not reg.get("missao") or not reg["missao"].get("texto"):
            if "minerva" in nome_l:
                reg["missao"] = {
                    "texto": "Orquestrando o projeto e monitorando o time",
                    "situacao": "trabalhando",
                    "previsao": "Ativa",
                }
            elif reg.get("aguardando_recrutamento"):
                reg["missao"] = {
                    "texto": "Aguardando recrutamento do terminal pela Minerva",
                    "situacao": "esperando",
                    "esperando": "Minerva",
                    "previsao": "Recrutamento",
                }
            else:
                reg["missao"] = {
                    "texto": "Pronto para receber tarefas no Kanban",
                    "situacao": "na fila",
                    "previsao": "Próxima tarefa",
                }

    ids_existentes = {p.get("id") for p in quadro.get("pendencias", []) if p.get("id")}
    for pa in pendencias_auto:
        if pa["id"] not in ids_existentes:
            quadro.setdefault("pendencias", []).append(pa)


def descobrir_ecossistema_projeto(projeto_dir, contas_info, em_maestri: bool = True, runtime_proj: dict | None = None):
    """Mapeia Portas Ativas, Skills, MCPs e Sugestão Dinâmica de Modelos ativos no projeto/workspace."""
    runtime_proj = runtime_proj or {}
    host_id = runtime_proj.get("host") or ("maestri" if em_maestri else "ide-standalone")
    tem_ai_memory = (projeto_dir / ".ai-memory").exists() or (projeto_dir / ".ai-memory.toml").exists()
    tem_kanban = (projeto_dir / ".kanban" / "board.json").exists()
    tem_agents_gov = (projeto_dir / ".agents").exists()

    porta_atual = ESTADO_GLOBAL.get("porta_ativa") or 3333
    portas_ativas = escanear_portas_ativas(porta_atual, projeto_dir)

    skills = []
    if em_maestri:
        skills.append({
            "nome": "maestri & maestri-manager",
            "categoria": "Orquestração & Canvas",
            "papel": "Minerva",
            "estado": "ativa",
            "descricao": "Gerencia terminais, notas, portais e recrutamento multi-modelo (`maestri recruit` / `preset`).",
        })
    else:
        skills.append({
            "nome": "invoke_subagent / Swarm",
            "categoria": "Orquestração Nativa IDE",
            "papel": "Minerva",
            "estado": "ativa",
            "descricao": f"Delegação nativa em {runtime_proj.get('host_label') or host_id} sem terminais externos.",
        })

    skills.extend([
        {
            "nome": "minerva & ponytail",
            "categoria": "Governança & Diffs Mínimos",
            "papel": "Orquestrador / Time",
            "estado": "ativa" if tem_agents_gov else "pronta",
            "descricao": "Gate Triplo, specs em `docs/`, Kanban isolado e código enxuto sem alterações especulativas.",
        },
        {
            "nome": "painel-agents",
            "categoria": "Telemetria & Anti-Colisão",
            "papel": "Workspace",
            "estado": "ativa",
            "descricao": "Monitora sessões, cotas, Kanban e aloca portas livres exclusivas por projeto (`docs/ports.md`).",
        },
        {
            "nome": "api-and-interface-design & domain-modeling",
            "categoria": "Arquitetura & ADRs",
            "papel": "Minerva / Back-End",
            "estado": "ativa" if (projeto_dir / "docs" / "adr").exists() else "pronta",
            "descricao": "Modelagem de domínio, contratos (`docs/architecture.md`) e decisões `docs/adr/`.",
        },
        {
            "nome": "unslop & emil-design-eng",
            "categoria": "Design Systems & Anti-Slop UI",
            "papel": "Front-End Specialist",
            "estado": "ativa",
            "descricao": "Acabamento visual sem AI slop, design engineering, micro-interações e acessibilidade.",
        },
        {
            "nome": "playwright-cli & tdd",
            "categoria": "Qualidade & Testes E2E",
            "papel": "Test & QA Specialist",
            "estado": "mapeada",
            "descricao": "Testes automatizados, Playwright E2E e validação de build/lint.",
        },
        {
            "nome": "code-review & security-review",
            "categoria": "Auditoria & Segurança",
            "papel": "Reviewer & Auditor",
            "estado": "mapeada",
            "descricao": "Auditoria crítica, segurança, conformidade com spec e revisão final.",
        },
    ])

    pasta_skills_proj = projeto_dir / ".agents" / "skills"
    if pasta_skills_proj.exists():
        for sk in sorted(pasta_skills_proj.iterdir()):
            if sk.is_dir():
                skills.append({
                    "nome": sk.name,
                    "categoria": "Skill do Projeto",
                    "papel": "Time",
                    "estado": "ativa",
                    "descricao": f"Skill local detectada em .agents/skills/{sk.name}",
                })

    mcps = []
    mcp_proj_file = projeto_dir / ".mcp.json"
    if mcp_proj_file.is_file():
        try:
            mcp_doc = json.loads(mcp_proj_file.read_text(encoding="utf-8-sig", errors="ignore"))
            for srv_name in (mcp_doc.get("mcpServers") or {}).keys():
                detalhe = {
                    "context-mode": "Sandbox local FTS5 para filtrar saídas verbosas e economizar contexto",
                    "ai-memory": "Memória semântica isolada na raiz do projeto (`.ai-memory/` + SQLite)",
                }.get(srv_name, "Servidor MCP configurado em `.mcp.json` do projeto")
                mcps.append({
                    "nome": srv_name,
                    "tipo": "MCP do Projeto",
                    "estado": "ativo",
                    "detalhe": detalhe,
                })
        except Exception:
            pass
    if not any(m["nome"] == "ai-memory" for m in mcps):
        mcps.append({
            "nome": "ai-memory",
            "tipo": "MCP Persistência",
            "estado": "ativo" if tem_ai_memory else "disponível",
            "detalhe": "Memória semântica isolada na raiz do projeto (`.ai-memory/` + SQLite)",
        })
    if em_maestri:
        mcps.append({
            "nome": "maestri-ipc",
            "tipo": "Barramento Canvas",
            "estado": "ativo",
            "detalhe": "Comunicação entre agentes (`ask`, `check`, `recruit`, `portal`, `note`)",
        })

    if em_maestri:
        roteamento = [
            {
                "terminal": "Minerva (Orquestrador)",
                "ferramenta": "Antigravity",
                "modelo_sugerido": "Gemini Hydrogen / Argon (Tier N-1)",
                "motivo": "Janela de contexto ampla + coordenação rápida de Kanban e memória",
            },
            {
                "terminal": "Back-End Specialist",
                "ferramenta": "Codex CLI",
                "modelo_sugerido": "gpt-6-luna (medium)",
                "motivo": "Ideal para lógica de APIs, banco de dados e suítes determinísticas",
            },
            {
                "terminal": "Front-End Specialist",
                "ferramenta": "Antigravity / Claude",
                "modelo_sugerido": "Gemini Hydrogen / Claude Sonnet (Tier N-1)",
                "motivo": "UI/UX, componentes responsivos, motion e acabamento anti-slop",
            },
            {
                "terminal": "Test & QA Specialist",
                "ferramenta": "Codex CLI",
                "modelo_sugerido": "gpt-6-luna (medium)",
                "motivo": "Execução de testes unitários, E2E e validação de build",
            },
            {
                "terminal": "Reviewer & Auditor",
                "ferramenta": "Antigravity / Claude",
                "modelo_sugerido": "Claude Sonnet (Tier N-1)",
                "motivo": "Rigor em auditoria de segurança, arquitetura e code review",
            },
        ]
    else:
        roteamento = [
            {
                "terminal": "Minerva (Orquestrador)",
                "ferramenta": "Antigravity App",
                "modelo_sugerido": "Sessão Principal (Tier N-1)",
                "motivo": "Orquestração de spec, Kanban isolado e despacho de sub-agentes nativos",
            },
            {
                "terminal": "Front-End (`agent/ui`)",
                "ferramenta": "Sub-agente Nativo",
                "modelo_sugerido": "inherit (Tier N-1)",
                "motivo": "UI/UX, componentes e acabamento anti-slop na mesma conta Antigravity",
            },
            {
                "terminal": "Back-End (`agent/backend`)",
                "ferramenta": "Sub-agente Nativo",
                "modelo_sugerido": "inherit (Tier N-1)",
                "motivo": "APIs, regras de negócio e banco de dados via invoke_subagent",
            },
            {
                "terminal": "Test & QA (`agent/tests`)",
                "ferramenta": "Sub-agente Nativo",
                "modelo_sugerido": "flash / inherit",
                "motivo": "Validação de testes, lint e build com economia de cota",
            },
            {
                "terminal": "Reviewer (`agent/review`)",
                "ferramenta": "Sub-agente Nativo",
                "modelo_sugerido": "inherit / pro (Opt-In)",
                "motivo": "Revisão crítica de segurança, diffs e conformidade com `docs/spec.md`",
            },
        ]

    return {
        "projeto": projeto_dir.name,
        "caminho": str(projeto_dir),
        "governanca_ativa": tem_agents_gov,
        "porta_painel": porta_atual,
        "arquivo_portas": str(projeto_dir / "docs" / "ports.md"),
        "ports_file": (
            ".maestri/ports.json"
            if (
                _ler_runtime_projeto(projeto_dir).get("host") == "maestri"
                or bool(os.environ.get("MAESTRI_PIPE"))
                or (projeto_dir / ".maestri" / "roles").is_dir()
            )
            else ".agents/ports.json"
        ),
        "portas": portas_ativas,
        "skills": skills,
        "mcps": mcps,
        "roteamento_modelos": roteamento,
    }


def gerar_dados_mock(pasta_saida, porta_painel=3333):
    """Gera dados ricos e fictícios para testes visuais, desenvolvimento e refatoração da UI."""
    agora_dt = comum.agora()
    agora_iso = comum.iso(agora_dt)
    agora_epoch = time.time()
    projeto_dir = RAIZ

    leituras = [
        {
            "nome": "Minerva",
            "ferramenta": "agy",
            "ferramenta_nome": "Antigravity",
            "leitura": "ok",
            "motivo": None,
            "estado": "trabalhando",
            "estado_bruto": "working",
            "modelo": "Gemini 3.8 Flash",
            "esforco": "medium",
            "contexto_pct": 34,
            "sessao_5h_pct": 18,
            "semanal_pct": 15,
            "outras_cotas": {},
            "grupo_cota": "Gemini",
            "branch": "main",
            "prompt_vazio": False,
            "trabalhando_ha": "2m 14s",
            "ultima_resposta_as": "19h10",
            "atividade": "Orquestrando o fluxo do Team CODES e inspecionando arquitetura modular",
            "ultima_fala": "Spec técnica aprovada e tarefas alocadas nos terminais.",
            "aviso": None,
            "conta": "lukas.feitosa@gmail.com",
            "prs": [
                {
                    "numero": 42,
                    "titulo": "feat(core): orquestracao e telemetria",
                    "ci": "passando",
                    "aprovado": True,
                    "url": "https://github.com/lukas/painel-agents/pull/42",
                }
            ],
            "missao": {
                "texto": "Orquestração do Team CODES",
                "situacao": "trabalhando",
                "esperando": None,
                "previsao": "Ciclo atual",
            },
        },
        {
            "nome": "Back-End",
            "ferramenta": "codex",
            "ferramenta_nome": "Codex CLI",
            "leitura": "ok",
            "motivo": None,
            "estado": "trabalhando",
            "estado_bruto": "Working",
            "modelo": "gpt-5.6-luna",
            "esforco": "high",
            "contexto_pct": 58,
            "sessao_5h_pct": 32,
            "semanal_pct": 28,
            "outras_cotas": {},
            "grupo_cota": "",
            "branch": "feat/api-routes",
            "prompt_vazio": False,
            "trabalhando_ha": "5m 20s",
            "ultima_resposta_as": "19h12",
            "atividade": "Construindo rotas de API com validação Zod e cache inteligente",
            "ultima_fala": "Endpoints REST implementados com cobertura de testes unitários.",
            "aviso": None,
            "conta": "lukas.feitosa@gmail.com",
            "prs": [
                {
                    "numero": 43,
                    "titulo": "feat(api): streaming e middleware de seguranca",
                    "ci": "passando",
                    "aprovado": False,
                    "url": "https://github.com/lukas/painel-agents/pull/43",
                }
            ],
            "missao": {
                "texto": "Implementação da API e Endpoints",
                "situacao": "trabalhando",
                "esperando": None,
                "previsao": "12 min",
            },
        },
        {
            "nome": "Front-End",
            "ferramenta": "claude",
            "ferramenta_nome": "Claude Code",
            "leitura": "ok",
            "motivo": None,
            "estado": "trabalhando",
            "estado_bruto": "tool_use",
            "modelo": "claude-sonnet-4-6",
            "esforco": "high",
            "contexto_pct": 44,
            "sessao_5h_pct": 25,
            "semanal_pct": 19,
            "outras_cotas": {},
            "grupo_cota": "",
            "branch": "feat/ui-3d-cards",
            "prompt_vazio": False,
            "trabalhando_ha": "1m 15s",
            "ultima_resposta_as": "19h14",
            "atividade": "Refatorando cartões 3D com perspectiva e gradientes dinâmicos",
            "ultima_fala": "Ajustei o contraste WCAG AAA e transições a 60 FPS nas cápsulas.",
            "aviso": None,
            "conta": "lukas.feitosa@gmail.com",
            "prs": [
                {
                    "numero": 44,
                    "titulo": "fix(ui): tilt 3D e sombras nos cards de cota",
                    "ci": "passando",
                    "aprovado": True,
                    "url": "https://github.com/lukas/painel-agents/pull/44",
                }
            ],
            "missao": {
                "texto": "Redesign dos Cards 3D e Responsividade",
                "situacao": "trabalhando",
                "esperando": None,
                "previsao": "8 min",
            },
        },
        {
            "nome": "QA / Test",
            "ferramenta": "codex",
            "ferramenta_nome": "Codex CLI",
            "leitura": "ok",
            "motivo": None,
            "estado": "ocioso",
            "estado_bruto": "idle",
            "modelo": "gpt-5.6-luna",
            "esforco": "medium",
            "contexto_pct": 21,
            "sessao_5h_pct": 14,
            "semanal_pct": 10,
            "outras_cotas": {},
            "grupo_cota": "",
            "branch": "test/e2e-suite",
            "prompt_vazio": True,
            "trabalhando_ha": None,
            "ultima_resposta_as": "19h08",
            "atividade": None,
            "ultima_fala": "Todos os 42 testes E2E executados com sucesso (100% verde).",
            "aviso": None,
            "conta": "lukas.feitosa@gmail.com",
            "prs": [],
            "missao": {
                "texto": "Validação E2E com Playwright",
                "situacao": "ocioso",
                "esperando": None,
                "previsao": "Aguardando novo commit",
            },
        },
        {
            "nome": "Reviewer",
            "ferramenta": "claude",
            "ferramenta_nome": "Claude Code",
            "leitura": "ok",
            "motivo": None,
            "estado": "ocioso",
            "estado_bruto": "idle",
            "modelo": "claude-sonnet-4-6",
            "esforco": "high",
            "contexto_pct": 29,
            "sessao_5h_pct": 16,
            "semanal_pct": 12,
            "outras_cotas": {},
            "grupo_cota": "",
            "branch": "main",
            "prompt_vazio": True,
            "trabalhando_ha": None,
            "ultima_resposta_as": "19h05",
            "atividade": None,
            "ultima_fala": "Auditoria de permissões e segurança concluída: nenhuma vulnerabilidade.",
            "aviso": None,
            "conta": "lukas.feitosa@gmail.com",
            "prs": [],
            "missao": {
                "texto": "Auditoria de Código e Políticas de Segurança",
                "situacao": "ocioso",
                "esperando": None,
                "previsao": "Aguardando PR #43",
            },
        },
    ]

    contas_lista = [
        {
            "id": "antigravity:demo@painel.local",
            "ferramenta": "agy",
            "ferramenta_nome": "Antigravity",
            "titulo": "Google AI Pro",
            "email": "demo@painel.local",
            "plano": "Google AI Pro",
            "agentes": ["Minerva"],
            "terminais": ["Minerva"],
            "modelo": "Gemini 3.8 Flash",
            "esforco": "medium",
            "situacao": "ok",
            "consultando": False,
            "intervalo_s": 1200,
            "lido_em_epoch": agora_epoch,
            "erro": None,
            "erro_detalhe": None,
            "modelos_cota": [
                {"nome": "Gemini 3.8 Flash", "usado_pct": 18, "pool": "Pool Gemini"},
                {"nome": "Gemini 3.1 Pro", "usado_pct": 18, "pool": "Pool Gemini"},
                {"nome": "Claude / GPT (3P)", "usado_pct": 6, "pool": "Pool 3P"},
            ],
            "barras": [
                {
                    "grupo": "Gemini",
                    "tipo": "5h",
                    "rotulo": "Gemini · 5 horas",
                    "usado_pct": 18,
                    "renova_epoch": agora_epoch + 11700,
                    "janela_min": 300,
                    "origem": "tela",
                    "lido_em_epoch": agora_epoch,
                    "como_soube": "status line",
                    "membros": ["Gemini 3.8 Flash", "Gemini 3.1 Pro"],
                },
                {
                    "grupo": "Gemini",
                    "tipo": "semana",
                    "rotulo": "Gemini · Semana",
                    "usado_pct": 15,
                    "renova_epoch": agora_epoch + 432000,
                    "janela_min": 10080,
                    "origem": "tela",
                    "lido_em_epoch": agora_epoch,
                    "como_soube": "status line",
                },
            ],
        },
        {
            "id": "codex:demo@painel.local",
            "ferramenta": "codex",
            "ferramenta_nome": "Codex",
            "titulo": "Codex (Plus / Pro)",
            "email": "demo@painel.local",
            "plano": "Plus / Pro",
            "agentes": ["Back-End", "QA / Test"],
            "terminais": ["Back-End", "QA / Test"],
            "modelo": "gpt-5.6-luna",
            "esforco": "high",
            "situacao": "ok",
            "consultando": False,
            "intervalo_s": 300,
            "lido_em_epoch": agora_epoch,
            "erro": None,
            "erro_detalhe": None,
            "modelos_cota": [
                {"nome": "gpt-5.6-luna", "usado_pct": 32, "pool": "5h"},
                {"nome": "gpt-5.6-luna-mini", "usado_pct": 11, "pool": "5h"},
            ],
            "barras": [
                {
                    "grupo": "",
                    "tipo": "5h",
                    "rotulo": "5 horas",
                    "usado_pct": 32,
                    "renova_epoch": agora_epoch + 9600,
                    "janela_min": 300,
                    "origem": "cli",
                    "lido_em_epoch": agora_epoch,
                },
                {
                    "grupo": "",
                    "tipo": "semana",
                    "rotulo": "Semana",
                    "usado_pct": 28,
                    "renova_epoch": agora_epoch + 345600,
                    "janela_min": 10080,
                    "origem": "cli",
                    "lido_em_epoch": agora_epoch,
                },
            ],
        },
        {
            "id": "claude:demo@painel.local",
            "ferramenta": "claude",
            "ferramenta_nome": "Claude Code",
            "titulo": "Claude Pro / Team",
            "email": "demo@painel.local",
            "plano": "Pro / Team",
            "agentes": ["Front-End", "Reviewer"],
            "terminais": ["Front-End", "Reviewer"],
            "modelo": "claude-sonnet-4-6",
            "esforco": "high",
            "situacao": "ok",
            "consultando": False,
            "intervalo_s": 300,
            "lido_em_epoch": agora_epoch,
            "erro": None,
            "erro_detalhe": None,
            "modelos_cota": [
                {"nome": "claude-sonnet-4-6", "usado_pct": 25, "pool": "5h"},
                {"nome": "claude-opus-4-6", "usado_pct": 12, "pool": "Semana"},
            ],
            "barras": [
                {
                    "grupo": "",
                    "tipo": "5h",
                    "rotulo": "5 horas",
                    "usado_pct": 25,
                    "renova_epoch": agora_epoch + 15000,
                    "janela_min": 300,
                    "origem": "tela",
                    "lido_em_epoch": agora_epoch,
                },
                {
                    "grupo": "",
                    "tipo": "semana",
                    "rotulo": "Semana",
                    "usado_pct": 19,
                    "renova_epoch": agora_epoch + 518400,
                    "janela_min": 10080,
                    "origem": "tela",
                    "lido_em_epoch": agora_epoch,
                },
            ],
        },
    ]

    contas_info = {
        "consultadas": True,
        "erro": None,
        "intervalos_s": {"codex": 300, "claude": 300, "antigravity": 1200},
        "lista": contas_lista,
    }

    pendencias = [
        {
            "id": "pend-spec-1",
            "tipo": "pergunta",
            "texto": "Aprovação de Arquitetura e Alocação do Team CODES",
            "criada_em": agora_iso,
            "recomendacao": "Aprovar a especificação em docs/spec.md e autorizar o roteamento de modelos sugerido pela Minerva.",
            "destrava": "Recrutamento dos terminais Back-End, Front-End, QA e Reviewer com modelos otimizados",
            "tempo": "1 min",
            "passos": [
                "Revise os contratos de arquitetura em `docs/architecture.md` e decisões em `docs/adr/`",
                "Confirme a alocação consultiva de modelos para o Team CODES",
                "Clique em Aprovar ou envie o OK no terminal da Minerva",
            ],
            "fontes": ["docs/spec.md", "docs/architecture.md", ".kanban/board.json"],
        },
        {
            "id": "pend-sec-2",
            "tipo": "acao",
            "texto": "Auditoria de Variáveis de Ambiente e Segredos (.env)",
            "criada_em": agora_iso,
            "recomendacao": "Validar que nenhuma chave de API ou credencial está exposta no repositório antes do merge.",
            "destrava": "Pipeline de CI/CD e deploy seguro em produção",
            "tempo": "30s",
            "passos": [
                "Verifique se o `.env.example` sanitizado contém todos os novos parâmetros",
                "Confirme que `.env` está presente no `.gitignore`",
            ],
            "fontes": [".env.example", ".gitignore", "SECURITY.md"],
        },
    ]

    resolvidas = ESTADO_GLOBAL.get("mock_pendencias_resolvidas", set())
    pendencias_ativas = [p for p in pendencias if p.get("id") not in resolvidas]

    quadro = {
        "versao": 1,
        "editado_em": agora_iso,
        "missoes": {a["nome"].lower(): a["missao"] for a in leituras},
        "pendencias": pendencias_ativas,
        "erro": None,
    }

    try:
        comum.gravar_atomico(
            pasta_saida / "kanban.json",
            json.dumps(MOCK_BOARD, ensure_ascii=False, indent=2),
        )
    except Exception:
        pass

    ecossistema = descobrir_ecossistema_projeto(RAIZ, contas_info)
    ecossistema["portas"] = [
        {
            "porta": porta_painel,
            "endereco": "127.0.0.1",
            "pid": os.getpid(),
            "processo": "python (painel-agents)",
            "servico": "Painel de Agentes (Telemetria & Cotas)",
            "escopo": "projeto",
            "url": f"http://localhost:{porta_painel}/",
            "urls_extras": [{"rotulo": "Painel", "url": f"http://localhost:{porta_painel}/"}],
            "status": "Ativo · Modo Mock Dev",
        },
        {
            "porta": 5173,
            "endereco": "127.0.0.1",
            "pid": 4128,
            "processo": "node.exe",
            "servico": "Vite Dev Server (Frontend App)",
            "escopo": "projeto",
            "url": "http://localhost:5173",
            "status": "Ativo no Workspace",
        },
        {
            "porta": 8000,
            "endereco": "127.0.0.1",
            "pid": 5892,
            "processo": "python.exe",
            "servico": "FastAPI Service (Backend REST)",
            "escopo": "projeto",
            "url": "http://localhost:8000",
            "status": "Ativo no Workspace",
        },
    ]

    mock_logs = [
        {
            "id": "log-m-1",
            "timestamp": agora_iso,
            "autor": "Front-End",
            "acao": "Atualizou estilização dos cards de cota 3D",
            "detalhe": "Efeito tilt e sombreamento suave aplicados com sucesso",
            "tipo": "sucesso",
        },
        {
            "id": "log-m-2",
            "timestamp": agora_iso,
            "autor": "Back-End",
            "acao": "Rotas de API com validação Zod concluídas",
            "detalhe": "Endpoints /api/architecture e /api/kanban sincronizados",
            "tipo": "info",
        },
        {
            "id": "log-m-3",
            "timestamp": agora_iso,
            "autor": "QA / Test",
            "acao": "Executou suíte de testes de integração",
            "detalhe": "42/42 cenários aprovados sem regressões",
            "tipo": "sucesso",
        },
        {
            "id": "log-m-4",
            "timestamp": agora_iso,
            "autor": "Minerva",
            "acao": "Aprovou o plano de execução e distribuiu missões",
            "detalhe": "Team CODES operando com alocação ótima de modelos",
            "tipo": "info",
        },
        {
            "id": "log-m-5",
            "timestamp": agora_iso,
            "autor": "Reviewer",
            "acao": "Auditoria de permissões e segurança concluída",
            "detalhe": "Nenhuma credencial exposta ou vulnerabilidade detectada",
            "tipo": "sucesso",
        },
        {
            "id": "log-m-6",
            "timestamp": agora_iso,
            "autor": "Sistema",
            "acao": "Painel de Agentes iniciado em modo Demonstração / Mock",
            "detalhe": "Dados fictícios carregados para desenvolvimento e ajustes de UI",
            "tipo": "info",
        },
    ]

    dados = {
        "versao": "2.2.0",
        "gerado_em": agora_iso,
        "gerado_em_epoch": agora_epoch,
        "origem": "mock",
        "agentes": leituras,
        "quadro": quadro,
        "prs": {
            "consultado": True,
            "erro": None,
            "lido_em_epoch": agora_epoch,
            "intervalo_s": 300,
            "sem_dono": [],
        },
        "contas": contas_info,
        "ecossistema": ecossistema,
        "logs": mock_logs,
        "resumo": {
            "total": len(leituras),
            "trabalhando": 3,
            "ociosos": 2,
        },
    }

    pasta_saida.mkdir(parents=True, exist_ok=True)
    json_str = json.dumps(dados, ensure_ascii=False)
    comum.gravar_atomico(pasta_saida / "dados.json", json.dumps(dados, ensure_ascii=False, indent=2))

    js_payload = f"""(function() {{
  var d = {json_str};
  window.DADOS_DO_PAINEL = d;
  if (typeof window.__painelDados === "function") {{
    window.__painelDados(d);
  }}
}})();"""
    comum.gravar_atomico(pasta_saida / "dados.js", js_payload)

    return dados


def _ler_ultimas_linhas(path: Path, max_bytes: int = 16384) -> list[str]:
    """Lê as últimas linhas de um arquivo JSONL sem carregar arquivos grandes inteiros."""
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            chunk = f.read().decode("utf-8", errors="ignore")
        linhas = chunk.splitlines()
        if size > max_bytes and len(linhas) > 1:
            linhas = linhas[1:]
        return linhas
    except OSError:
        return []


def _descobrir_agentes_nativos_standalone(projeto_dir: Path, host_id: str, runtime_proj: dict, agora_epoch: float) -> list[dict]:
    """Descobre sessões e sub-agentes nativos ativos no workspace fora do Maestri (Orca, Codex CLI, Claude CLI, Antigravity)."""
    resultados = []
    home = Path.home()
    try:
        proj_norm = str(projeto_dir.resolve()).lower()
    except OSError:
        proj_norm = str(projeto_dir).lower()
    limite_idade = 10800.0  # últimas 3 horas

    # 1. Codex / Orca-Codex (~/.codex/sessions/**/*.jsonl)
    if host_id in ("orca-codex", "codex-cli", "ide-standalone"):
        sess_root = home / ".codex" / "sessions"
        if sess_root.is_dir():
            try:
                arqs = sorted(
                    (p for p in sess_root.rglob("*.jsonl") if (agora_epoch - p.stat().st_mtime) <= limite_idade),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )[:30]
            except OSError:
                arqs = []

            pais_vistos = 0
            subs_vistos = 0
            for arq in arqs:
                try:
                    st = arq.stat()
                    idade = agora_epoch - st.st_mtime
                    with arq.open("r", encoding="utf-8", errors="ignore") as f:
                        primeira = f.readline().strip()
                    if not primeira:
                        continue
                    meta_ev = json.loads(primeira)
                    payload = meta_ev.get("payload") or {}
                    cwd_str = str(payload.get("cwd") or "").strip()
                    if not cwd_str:
                        continue
                    try:
                        cwd_norm = str(Path(cwd_str).resolve()).lower()
                    except OSError:
                        cwd_norm = cwd_str.lower()
                    if cwd_norm != proj_norm:
                        continue

                    src = payload.get("source")
                    sub_info = (src.get("subagent") or {}).get("thread_spawn") if isinstance(src, dict) else None
                    eh_sub = isinstance(sub_info, dict)
                    if eh_sub and subs_vistos >= 6:
                        continue
                    if not eh_sub and pais_vistos >= 1:
                        continue

                    modelo_sess = None
                    atividade_txt = None
                    aviso_txt = None
                    terminou = None
                    for ln in reversed(_ler_ultimas_linhas(arq)):
                        ln = ln.strip()
                        if not ln:
                            continue
                        try:
                            ev = json.loads(ln)
                        except Exception:
                            continue
                        ev_type = ev.get("type")
                        ev_p = ev.get("payload") or {}
                        if not modelo_sess and ev_type == "turn_context":
                            modelo_sess = ev_p.get("model")
                        if terminou is None:
                            if ev_type == "event_msg" and ev_p.get("type") in ("task_complete", "turn_aborted"):
                                terminou = True
                                err_ev = ev_p.get("error")
                                if isinstance(err_ev, dict) and err_ev.get("message"):
                                    aviso_txt = str(err_ev.get("message")).splitlines()[0][:120]
                            elif ev_type == "event_msg" and ev_p.get("type") in ("task_started", "user_message"):
                                terminou = False
                        if not atividade_txt:
                            if aviso_txt:
                                atividade_txt = "Limite de cota atingido"
                            elif ev_type == "response_item" and ev_p.get("type") in ("function_call", "custom_tool_call"):
                                fn = ev_p.get("name") or "ferramenta"
                                atividade_txt = f"Executando {fn}"
                            elif ev_type == "event_msg" and ev_p.get("type") == "agent_message":
                                msg_raw = str(ev_p.get("message") or "").strip()
                                msg = msg_raw.splitlines()[0] if msg_raw else ""
                                if msg:
                                    atividade_txt = msg[:90]

                    # Em Codex/Orca, enquanto o turno não emitiu task_complete/turn_aborted (até 30 min), está ativo
                    trabalhando_agora = (terminou is False or (terminou is None and idade < 900.0)) and (idade < 1800.0)
                    estado = "trabalhando" if trabalhando_agora else "ocioso"
                    if eh_sub:
                        subs_vistos += 1
                        apelido = sub_info.get("agent_nickname") or f"Sub-{subs_vistos}"
                        papel_sub = sub_info.get("agent_role")
                        nome_exib = f"Sub-agente · {apelido}" + (f" ({papel_sub})" if papel_sub else "")
                        missao_txt = atividade_txt or ("Sub-agente em execução" if trabalhando_agora else "Sub-agente concluído")
                    else:
                        pais_vistos += 1
                        nome_exib = "Minerva (Orquestrador)"
                        missao_txt = atividade_txt or "Orquestrando workspace via sub-agentes nativos"

                    reg = leitor._resultado_base("codex")
                    reg.update({
                        "nome": nome_exib,
                        "ferramenta_nome": runtime_proj.get("host_label") or "Orca / Codex",
                        "modelo": modelo_sess or ("Codex (Sub-agente)" if eh_sub else "Codex"),
                        "leitura": "ok",
                        "estado": estado,
                        "aviso": aviso_txt,
                        "atividade": atividade_txt or ("Processando tarefa..." if trabalhando_agora else "Aguardando próxima ação"),
                        "missao": {
                            "texto": missao_txt,
                            "situacao": estado,
                            "previsao": "Ao vivo" if trabalhando_agora else "Modo IDE",
                        },
                        "conta": "sessao@codex",
                        "prs": [],
                    })
                    resultados.append(reg)
                except Exception:
                    continue

            # Se há sub-agentes trabalhando agora no workspace, oculta sub-agentes antigos já concluídos (> 3 min)
            tem_sub_ativo = any(r.get("estado") == "trabalhando" and r.get("nome", "").startswith("Sub-agente") for r in resultados)
            if tem_sub_ativo:
                resultados = [
                    r for r in resultados
                    if (not r.get("nome", "").startswith("Sub-agente")) or r.get("estado") == "trabalhando"
                ]

    # 2. Claude Code (~/.claude/projects/<slug>/*.jsonl)
    if host_id in ("orca-claude", "claude-cli", "ide-standalone"):
        claude_projs = home / ".claude" / "projects"
        if claude_projs.is_dir():
            proj_slug_hints = {
                projeto_dir.name.lower(),
                re.sub(r"[^a-zA-Z0-9]+", "-", str(projeto_dir)).strip("-").lower(),
            }
            for pasta in claude_projs.iterdir():
                if not pasta.is_dir():
                    continue
                p_low = pasta.name.lower()
                if not any(h and h in p_low for h in proj_slug_hints):
                    continue
                try:
                    arqs = sorted(
                        (p for p in pasta.glob("*.jsonl") if (agora_epoch - p.stat().st_mtime) <= limite_idade),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )[:4]
                except OSError:
                    arqs = []
                for idx, arq in enumerate(arqs):
                    idade = agora_epoch - arq.stat().st_mtime
                    trabalhando_agora = idade < 45.0
                    estado = "trabalhando" if trabalhando_agora else "ocioso"
                    reg = leitor._resultado_base("claude")
                    reg.update({
                        "nome": "Minerva (Claude)" if idx == 0 else f"Claude Sub-sessão {idx}",
                        "ferramenta_nome": runtime_proj.get("host_label") or "Claude Code",
                        "modelo": "Claude Code",
                        "leitura": "ok",
                        "estado": estado,
                        "atividade": "Processando no workspace..." if trabalhando_agora else "Sessão recente no workspace",
                        "missao": {
                            "texto": "Orquestrando workspace Claude Code",
                            "situacao": estado,
                            "previsao": "Ao vivo" if trabalhando_agora else "Modo IDE",
                        },
                        "conta": "sessao@claude",
                        "prs": [],
                    })
                    resultados.append(reg)

    # 3. Antigravity App / CLI (~/.gemini/antigravity*/brain/*/.system_generated/logs/transcript.jsonl)
    if host_id in ("antigravity-app", "ide-standalone") and not resultados:
        for base in (home / ".gemini" / "antigravity" / "brain", home / ".gemini" / "antigravity-cli" / "brain"):
            if not base.is_dir():
                continue
            try:
                logs = sorted(
                    (
                        p / ".system_generated" / "logs" / "transcript.jsonl"
                        for p in base.iterdir()
                        if p.is_dir() and (p / ".system_generated" / "logs" / "transcript.jsonl").is_file()
                    ),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )[:6]
            except OSError:
                logs = []
            for arq in logs:
                try:
                    idade = agora_epoch - arq.stat().st_mtime
                    if idade > limite_idade:
                        continue
                    with arq.open("r", encoding="utf-8", errors="ignore") as f:
                        head = f.read(12000).lower()
                    if proj_norm not in head and projeto_dir.name.lower() not in head:
                        continue
                    trabalhando_agora = idade < 45.0
                    estado = "trabalhando" if trabalhando_agora else "ocioso"
                    reg = leitor._resultado_base("agy")
                    reg.update({
                        "nome": "Minerva (Antigravity)",
                        "ferramenta_nome": runtime_proj.get("host_label") or "Antigravity App",
                        "modelo": "Antigravity (Sub-agentes Nativos)",
                        "leitura": "ok",
                        "estado": estado,
                        "atividade": "Orquestrando/executando no workspace..." if trabalhando_agora else "Sessão recente no Antigravity",
                        "missao": {
                            "texto": "Orquestrando workspace via sub-agentes nativos",
                            "situacao": estado,
                            "previsao": "Ao vivo" if trabalhando_agora else "Modo IDE",
                        },
                        "conta": "sessao@agy",
                        "prs": [],
                    })
                    resultados.append(reg)
                    break
                except Exception:
                    continue
            if resultados:
                break

    return resultados


def ciclo_coleta(terminais, pasta_saida):
    """Executa uma rodada de leitura dos agentes e salva publico/dados.json e dados.js."""
    if ESTADO_GLOBAL.get("modo_mock"):
        return gerar_dados_mock(pasta_saida, ESTADO_GLOBAL.get("porta_ativa", 3333))

    projeto_dir = localizar_projeto_ativo()
    runtime_proj = _ler_runtime_projeto(projeto_dir)
    em_maestri_runtime = runtime_proj.get("host") == "maestri" or bool(os.environ.get("MAESTRI_PIPE"))

    mapa = comum.carregar_mapa(projeto_dir=projeto_dir)
    agentes_cfg = mapa.get("agentes", [])

    if hasattr(terminais, "listar_agentes_detalhado"):
        try:
            try:
                descobertos = terminais.listar_agentes_detalhado(projeto_dir=projeto_dir)
            except TypeError:
                descobertos = terminais.listar_agentes_detalhado()
            if descobertos:
                nomes_atuais = {a["nome"] for a in agentes_cfg}
                for d in descobertos:
                    if d["nome"] not in nomes_atuais:
                        agentes_cfg.append(d)
        except Exception:
            pass
    elif hasattr(terminais, "listar_agentes"):
        try:
            try:
                descobertos = terminais.listar_agentes(projeto_dir=projeto_dir)
            except TypeError:
                descobertos = terminais.listar_agentes()
            if descobertos:
                nomes_atuais = {a["nome"] for a in agentes_cfg}
                for d in descobertos:
                    if isinstance(d, str):
                        d = {"nome": d, "ferramenta": "auto", "terminal": d}
                    if d["nome"] not in nomes_atuais:
                        agentes_cfg.append(d)
        except Exception:
            pass

    em_maestri = em_maestri_runtime or bool(agentes_cfg)
    if runtime_proj.get("host") and runtime_proj.get("host") != "maestri" and not os.environ.get("MAESTRI_PIPE"):
        em_maestri = False

    agora_iso = comum.iso(comum.agora())
    agora_epoch = time.time()

    leituras = []
    trabalhando = 0
    ociosos = 0

    for a in agentes_cfg:
        nome = a["nome"]
        ferramenta = a.get("ferramenta", "auto")
        texto, erro = terminais.tela(nome)

        if erro:
            reg = leitor.sem_leitura(ferramenta, erro)
            if "not found" in str(erro).lower() or "não encontrado" in str(erro).lower():
                reg["motivo"] = "Aguardando recrutamento no Maestri"
                reg["aguardando_recrutamento"] = True
        else:
            reg = leitor.ler_tela(texto, ferramenta)

        reg["nome"] = nome
        ferr_real = reg.get("ferramenta") or ferramenta

        # Dedução inteligente de modelo / ferramenta por role caso não venha da tela
        if not reg.get("modelo") or reg.get("ferramenta_nome") in ("Agente IA", None):
            nome_low = nome.lower()
            for chave_role, (ferr_sugerida, mod_sugerido) in MAPA_ROLES_MODELOS.items():
                if chave_role in nome_low:
                    reg["ferramenta_nome"] = ferr_sugerida
                    if not reg.get("modelo"):
                        reg["modelo"] = mod_sugerido
                    break

        if not reg.get("ferramenta_nome"):
            reg["ferramenta_nome"] = NOME_FERRAMENTA.get(ferr_real, "Agente IA")

        reg["conta"] = reg.get("conta") or "conta@local"
        reg.setdefault("prs", [])
        reg.setdefault("missao", None)

        if reg.get("estado") == "trabalhando":
            trabalhando += 1
        elif reg.get("estado") == "ocioso":
            ociosos += 1

        leituras.append(reg)

    quadro = comum.carregar_quadro() if hasattr(comum, "carregar_quadro") else {"pendencias": [], "missoes": {}}
    quadro.setdefault("pendencias", [])
    quadro.setdefault("missoes", {})
    quadro.setdefault("editado_em", agora_iso)
    quadro.setdefault("erro", None)

    projeto_dir = localizar_projeto_ativo()
    sincronizar_kanban_e_missoes(projeto_dir, leituras, quadro, agora_iso)

    host_id = runtime_proj.get("host") or ("maestri" if em_maestri else "ide-standalone")
    if not leituras and not em_maestri:
        nativos = _descobrir_agentes_nativos_standalone(projeto_dir, host_id, runtime_proj, agora_epoch)
        if nativos:
            for reg_n in nativos:
                leituras.append(reg_n)
                if reg_n.get("estado") == "trabalhando":
                    trabalhando += 1
                else:
                    ociosos += 1
        else:
            host_lbl = runtime_proj.get("host_label") or "Antigravity App / IDE Standalone"
            cards_prog = []
            kb_file = projeto_dir / ".kanban" / "board.json"
            if kb_file.is_file():
                try:
                    kb_doc = json.loads(kb_file.read_text(encoding="utf-8", errors="ignore"))
                    cards_prog = [c for c in (kb_doc.get("cartoes") or []) if c.get("colunaId") == "col-progresso"]
                except Exception:
                    pass
            reg_orq = leitor._resultado_base("agy")
            reg_orq.update({
                "nome": "Minerva (Orquestrador)",
                "ferramenta_nome": host_lbl,
                "modelo": "Sub-agentes Nativos / Swarm",
                "leitura": "ok",
                "estado": "trabalhando" if cards_prog else "ocioso",
                "atividade": f"{len(cards_prog)} task(s) em andamento" if cards_prog else "Aguardando demanda no IDE (fora do Maestri)",
                "missao": {
                    "texto": cards_prog[0].get("titulo") if cards_prog else "Orquestrando workspace via sub-agentes nativos",
                    "situacao": "trabalhando" if cards_prog else "ocioso",
                    "previsao": "Modo IDE",
                },
                "conta": "sessao@ide",
                "prs": [],
            })
            leituras.append(reg_orq)
            if reg_orq["estado"] == "trabalhando":
                trabalhando += 1
            else:
                ociosos += 1

    contas_info = descobrir_contas_local(leituras, agora_epoch, em_maestri=em_maestri, host_id=host_id)
    ecossistema = descobrir_ecossistema_projeto(projeto_dir, contas_info, em_maestri=em_maestri, runtime_proj=runtime_proj)

    prs = {
        "consultado": False,
        "erro": None,
        "lido_em_epoch": None,
        "intervalo_s": 300,
        "sem_dono": [],
    }

    logs_lista = carregar_logs(projeto_dir)

    origem_label = "maestri" if em_maestri and hasattr(terminais, "cli") else (runtime_proj.get("host") or ("tmux" if not hasattr(terminais, "cli") else "ide-standalone"))
    dados = {
        "versao": "2.2.0",
        "gerado_em": agora_iso,
        "gerado_em_epoch": agora_epoch,
        "origem": origem_label,
        "agentes": leituras,
        "quadro": quadro,
        "prs": prs,
        "contas": contas_info,
        "ecossistema": ecossistema,
        "logs": logs_lista,
        "resumo": {
            "total": len(leituras),
            "trabalhando": trabalhando,
            "ociosos": ociosos,
        },
    }

    pasta_saida.mkdir(parents=True, exist_ok=True)
    json_str = json.dumps(dados, ensure_ascii=False)
    comum.gravar_atomico(pasta_saida / "dados.json", json.dumps(dados, ensure_ascii=False, indent=2))

    js_payload = f"""(function() {{
  var d = {json_str};
  window.DADOS_DO_PAINEL = d;
  if (typeof window.__painelDados === "function") {{
    window.__painelDados(d);
  }}
}})();"""
    comum.gravar_atomico(pasta_saida / "dados.js", js_payload)

    return dados


class ServidorTCPExclusivo(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """TCPServer multi-thread que bloqueia hijack de porta no Windows usando SO_EXCLUSIVEADDRUSE."""
    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


class HandlerEstatico(http.server.SimpleHTTPRequestHandler):
    """Serve os arquivos de publico/ com CORS, /health e suporte a POST /refresh."""

    extensions_map = http.server.SimpleHTTPRequestHandler.extensions_map.copy()
    extensions_map.update({
        '.js': 'application/javascript; charset=utf-8',
        '.json': 'application/json; charset=utf-8',
        '.html': 'text/html; charset=utf-8',
        '.css': 'text/css; charset=utf-8',
    })

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(RAIZ / "publico"), **kwargs)

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        caminho_url = self.path.split("?", 1)[0]

        if caminho_url in ("/dados.json", "/dados.js", "/kanban.json"):
            pasta_saida = ESTADO_GLOBAL.get("pasta_saida") or (RAIZ / "publico")
            arq = Path(pasta_saida) / caminho_url.lstrip("/")
            if arq.is_file():
                corpo = arq.read_bytes()
                ctype = "application/javascript; charset=utf-8" if caminho_url.endswith(".js") else "application/json; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.end_headers()
                self.wfile.write(corpo)
                return

        if caminho_url in ("/kanban", "/kanban/"):
            self.path = "/kanban.html"
            return super().do_GET()

        if self.path.startswith("/api/kanban"):
            proj = localizar_projeto_ativo()
            board = obter_ou_criar_board(proj)
            corpo = json.dumps(board, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(corpo)
            return

        if self.path.startswith("/api/logs"):
            proj = localizar_projeto_ativo()
            logs = carregar_logs(proj)
            corpo = json.dumps(logs, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(corpo)
            return

        if self.path.startswith("/api/architecture") or self.path.startswith("/api/graph"):
            proj = localizar_projeto_ativo()
            dados_grafo = arquitetura.escanear_arquitetura(proj)
            corpo = json.dumps(dados_grafo, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(corpo)
            return

        if self.path.startswith("/health"):
            proj = localizar_projeto_ativo()
            corpo = json.dumps({
                "ok": True,
                "servico": "painel-agents",
                "versao": "2.2.0",
                "porta": ESTADO_GLOBAL.get("porta_ativa", 3333),
                "pid": os.getpid(),
                "projeto": proj.name,
                "caminho": str(proj),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(corpo)
            return
        super().do_GET()

    def do_POST(self):
        if self.path.startswith("/api/acao-pendencia"):
            try:
                tamanho = int(self.headers.get("Content-Length", 0))
                payload_bruto = self.rfile.read(tamanho)
                corpo = json.loads(payload_bruto.decode("utf-8"))
                pend_id = corpo.get("id", "")
                acao = corpo.get("acao", "aprovar")
                texto = corpo.get("texto", "")
                proj = localizar_projeto_ativo()

                if ESTADO_GLOBAL.get("mock_pendencias_resolvidas") is None:
                    ESTADO_GLOBAL["mock_pendencias_resolvidas"] = set()
                if pend_id:
                    ESTADO_GLOBAL["mock_pendencias_resolvidas"].add(str(pend_id))

                tipo_log = "sucesso" if acao in ("aprovar", "executar") else "aviso"
                verbo_passado = "aprovada" if acao == "aprovar" else ("rejeitada" if acao == "rejeitar" else f"{acao}da")
                registrar_log(
                    proj,
                    autor="Lukas",
                    acao=f"Pendência '{texto or pend_id}' {verbo_passado} com sucesso",
                    detalhe=f"Ação executada diretamente via Action Card do Painel de Agentes",
                    tipo=tipo_log,
                )

                if ESTADO_GLOBAL.get("pasta_saida"):
                    gerar_dados_mock(ESTADO_GLOBAL["pasta_saida"], ESTADO_GLOBAL.get("porta_ativa", 3333))

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "ok": True,
                    "mensagem": f"Ação '{texto or pend_id}' {verbo_passado} com sucesso!",
                    "id": pend_id,
                }, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "erro": str(e)}).encode("utf-8"))
            return

        if self.path.startswith("/api/kanban"):
            try:
                tamanho = int(self.headers.get("Content-Length", 0))
                payload_bruto = self.rfile.read(tamanho)
                dados_recebidos = json.loads(payload_bruto.decode("utf-8"))
                proj = localizar_projeto_ativo()
                salvar_board(proj, dados_recebidos)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')
            except Exception as e:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "erro": str(e)}).encode("utf-8"))
            return

        if self.path.startswith("/api/logs"):
            try:
                tamanho = int(self.headers.get("Content-Length", 0))
                payload_bruto = self.rfile.read(tamanho)
                corpo_json = json.loads(payload_bruto.decode("utf-8"))
                proj = localizar_projeto_ativo()
                ev = registrar_log(
                    proj,
                    autor=corpo_json.get("autor", "Minerva"),
                    acao=corpo_json.get("acao", "Movimentação registrada"),
                    detalhe=corpo_json.get("detalhe", ""),
                    tipo=corpo_json.get("tipo", "info"),
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "log": ev}, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "erro": str(e)}).encode("utf-8"))
            return

        if self.path.startswith("/api/architecture/dispatch"):
            try:
                tamanho = int(self.headers.get("Content-Length", 0))
                payload_bruto = self.rfile.read(tamanho)
                payload = json.loads(payload_bruto.decode("utf-8"))
                agente = payload.get("agente", "Minerva")
                modulo = payload.get("modulo", "")
                acao = payload.get("acao", "refatorar")
                prompt = payload.get("prompt")
                ok, msg = arquitetura.despachar_tarefa_modulo(agente, modulo, acao, prompt)
                self.send_response(200 if ok else 400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": ok, "mensagem": msg}, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "erro": str(e)}).encode("utf-8"))
            return

        if self.path.startswith("/refresh"):
            try:
                ESTADO_GLOBAL["cache_portas"]["lido_em"] = 0.0
                if ESTADO_GLOBAL["terminais"] is not None:
                    ciclo_coleta(ESTADO_GLOBAL["terminais"], ESTADO_GLOBAL["pasta_saida"])
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')
            except Exception as e:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "erro": str(e)}).encode("utf-8"))
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        pass


class HandlerKanban(http.server.SimpleHTTPRequestHandler):
    """Serve a aplicação do Kanban dedicada na porta 3334."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(RAIZ / "publico"), **kwargs)

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        # Na porta do Kanban, raiz '/' carrega o kanban.html automaticamente
        if self.path in ("/", ""):
            self.path = "/kanban.html"
            return super().do_GET()

        if self.path.startswith("/api/kanban"):
            proj = localizar_projeto_ativo()
            board = obter_ou_criar_board(proj)
            corpo = json.dumps(board, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(corpo)
            return

        super().do_GET()

    def do_POST(self):
        if self.path.startswith("/api/acao-pendencia"):
            try:
                tamanho = int(self.headers.get("Content-Length", 0))
                payload_bruto = self.rfile.read(tamanho)
                corpo = json.loads(payload_bruto.decode("utf-8"))
                pend_id = corpo.get("id", "")
                acao = corpo.get("acao", "aprovar")
                texto = corpo.get("texto", "")
                proj = localizar_projeto_ativo()

                if ESTADO_GLOBAL.get("mock_pendencias_resolvidas") is None:
                    ESTADO_GLOBAL["mock_pendencias_resolvidas"] = set()
                if pend_id:
                    ESTADO_GLOBAL["mock_pendencias_resolvidas"].add(str(pend_id))

                tipo_log = "sucesso" if acao in ("aprovar", "executar") else "aviso"
                verbo_passado = "aprovada" if acao == "aprovar" else ("rejeitada" if acao == "rejeitar" else f"{acao}da")
                registrar_log(
                    proj,
                    autor="Lukas",
                    acao=f"Pendência '{texto or pend_id}' {verbo_passado} com sucesso",
                    detalhe=f"Ação executada diretamente via Action Card do Painel de Agentes",
                    tipo=tipo_log,
                )

                if ESTADO_GLOBAL.get("pasta_saida"):
                    gerar_dados_mock(ESTADO_GLOBAL["pasta_saida"], ESTADO_GLOBAL.get("porta_ativa", 3333))

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "ok": True,
                    "mensagem": f"Ação '{texto or pend_id}' {verbo_passado} com sucesso!",
                    "id": pend_id,
                }, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "erro": str(e)}).encode("utf-8"))
            return

        if self.path.startswith("/api/kanban"):
            try:
                tamanho = int(self.headers.get("Content-Length", 0))
                payload_bruto = self.rfile.read(tamanho)
                dados_recebidos = json.loads(payload_bruto.decode("utf-8"))
                proj = localizar_projeto_ativo()
                salvar_board(proj, dados_recebidos)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')
            except Exception as e:
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "erro": str(e)}).encode("utf-8"))
            return

        self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def iniciar_servidores(porta_painel, porta_kanban=None):
    """Inicia o servidor HTTP do Painel (e opcionalmente o Kanban se explicitamente configurado)."""
    srv_painel = None
    srv_kanban = None

    try:
        srv_painel = ServidorTCPExclusivo(("0.0.0.0", porta_painel), HandlerEstatico)
        t1 = threading.Thread(target=srv_painel.serve_forever, daemon=True)
        t1.start()
    except Exception as e:
        print(f"[-] Erro ao subir Painel na porta {porta_painel}: {e}")

    if porta_kanban is not None:
        try:
            srv_kanban = ServidorTCPExclusivo(("0.0.0.0", porta_kanban), HandlerKanban)
            t2 = threading.Thread(target=srv_kanban.serve_forever, daemon=True)
            t2.start()
        except Exception as e:
            print(f"[-] Erro ao subir Kanban na porta {porta_kanban}: {e}")

    return srv_painel, srv_kanban


def main():
    parser = argparse.ArgumentParser(
        prog="painel",
        description="Painel de Agentes - Monitor em tempo real de tarefas, cotas, Portas e Skills para o Maestri."
    )
    parser.add_argument("--porta", type=int, default=3333, help="Porta HTTP preferencial (padrão: 3333, com salto inteligente se ocupada)")
    parser.add_argument("--intervalo", type=int, default=10, help="Intervalo de atualização em segundos (padrão: 10)")
    parser.add_argument("--sem-portal", action="store_true", help="Não abre o Portal do Maestri automaticamente")
    parser.add_argument("--mock", "--ficticio", "--demo", dest="mock", action="store_true", help="Executa com dados fictícios ricos para testes e desenvolvimento de UI")
    parser.add_argument("--navegador", "--browser", dest="navegador", action="store_true", help="Abre automaticamente o painel no navegador padrão")
    parser.add_argument("--kanban", action="store_true", help="Inicia também servidor Kanban na porta 3334 (desativado por padrão, pois são projetos independentes)")
    parser.add_argument("--uma-vez", action="store_true", help="Executa apenas uma coleta e sai")
    parser.add_argument("--ensure", action="store_true", help="Sai se já houver uma instância legítima do painel ativa")
    parser.add_argument("--projeto", type=str, default=None, help="Caminho do projeto ativo para sincronizar Kanban, Portas e Skills")
    args = parser.parse_args()

    if args.mock:
        ESTADO_GLOBAL["modo_mock"] = True

    if args.projeto:
        ESTADO_GLOBAL["workspace_projeto"] = args.projeto

    projeto_dir = localizar_projeto_ativo()

    # Verifica se já existe uma instância legítima do painel-agents rodando PARA ESTE MESMO PROJETO
    portas_para_checar = []
    for arq_ports in (projeto_dir / ".agents" / "ports.json", projeto_dir / ".maestri" / "ports.json"):
        if arq_ports.exists():
            try:
                salvo = json.loads(arq_ports.read_text(encoding="utf-8-sig", errors="ignore"))
                p_salva = int(salvo.get("painel_porta", 0))
                if p_salva and p_salva not in portas_para_checar:
                    portas_para_checar.append(p_salva)
            except Exception:
                pass
    for p_cand in range(args.porta, args.porta + 40):
        if p_cand not in portas_para_checar:
            portas_para_checar.append(p_cand)

    for p_check in portas_para_checar:
        health = consultar_health_painel(p_check)
        if health and _caminhos_iguais(health.get("caminho"), projeto_dir):
            ESTADO_GLOBAL["porta_ativa"] = p_check
            if args.ensure:
                print(f"[+] Painel legítimo para '{projeto_dir.name}' já está ativo na porta {p_check} (PID {health.get('pid')}).")
                return
            break

    # Seleciona a porta livre sem conflito (IPv4 + IPv6) — se 3333 estiver com outro projeto, salta para a próxima livre!
    if not args.uma_vez:
        porta_escolhida = achar_porta_inteligente(args.porta)
        ESTADO_GLOBAL["porta_ativa"] = porta_escolhida
    else:
        ESTADO_GLOBAL["porta_ativa"] = portas_para_checar[0]

    print("=" * 60)
    print("   🤖 PAINEL DE AGENTES (MAESTRI & MULTIPLATAFORMA)")
    print("=" * 60)

    terminais = obter_terminais()
    ESTADO_GLOBAL["terminais"] = terminais
    runtime_proj = _ler_runtime_projeto(projeto_dir)
    tipo = runtime_proj.get("host_label") or ("Maestri" if hasattr(terminais, "cli") else "Tmux")
    print(f"[+] Modo detectado: {tipo} | Projeto: {projeto_dir}")

    # Isola dados.json / dados.js / kanban.json dentro do cache do projeto (zero colisão entre workspaces)
    pasta_publica = projeto_dir / ".agents" / "cache" / "painel"
    pasta_publica.mkdir(parents=True, exist_ok=True)
    ESTADO_GLOBAL["pasta_saida"] = pasta_publica

    if args.uma_vez:
        dados_iniciais = ciclo_coleta(terminais, pasta_publica)
        total = dados_iniciais["resumo"]["total"]
        print(f"[+] Agentes detectados no workspace: {total}")
        for a in dados_iniciais["agentes"]:
            st = a.get("estado", "indeterminado")
            mod = a.get("modelo") or a.get("ferramenta") or "IA"
            print(f"    - {a['nome']}: {st} ({mod})")
        print(f"[+] Mapa de portas salvo em: {projeto_dir / 'docs' / 'ports.md'}")
        print("[+] Coleta única concluída.")
        return

    # Inicia o servidor web local dedicado do Painel (e só inicia Kanban se explicitamente solicitado via --kanban)
    porta_painel = ESTADO_GLOBAL["porta_ativa"]
    porta_kanban = None
    if args.kanban:
        porta_kanban = achar_porta_inteligente(3334)
        if porta_kanban == porta_painel:
            porta_kanban = achar_porta_inteligente(porta_painel + 1)
        ESTADO_GLOBAL["porta_kanban"] = porta_kanban
    else:
        ESTADO_GLOBAL["porta_kanban"] = None

    srv_painel, srv_kanban = iniciar_servidores(porta_painel, porta_kanban)

    url_painel = f"http://localhost:{porta_painel}/"

    if porta_painel != args.porta:
        print(f"[!] Porta {args.porta} ocupada por aplicação externa -> Painel realocado para {porta_painel}!")
    print(f"[+] Painel de Agentes ativo em: {url_painel}")
    if porta_kanban:
        print(f"[+] Kanban dedicado ativo em: http://localhost:{porta_kanban}/")
    print(f"[+] Mapa de portas sincronizado em: {projeto_dir / 'docs' / 'ports.md'}")

    dados_iniciais = ciclo_coleta(terminais, pasta_publica)
    total = dados_iniciais["resumo"]["total"]
    print(f"[+] Agentes detectados no workspace: {total}")
    for a in dados_iniciais["agentes"]:
        st = a.get("estado", "indeterminado")
        mod = a.get("modelo") or a.get("ferramenta") or "IA"
        print(f"    - {a['nome']}: {st} ({mod})")

    if not args.sem_portal and hasattr(terminais, "abrir_portal") and not args.mock:
        print("[+] Abrindo Portal no canvas do Maestri...")
        if terminais.abrir_portal(url_painel, "Painel de Agentes"):
            print("  ✔ Portal criado com sucesso no seu workspace!")
        else:
            print("  (Aviso: Para abrir manualmente, adicione um Portal apontando para a URL acima)")

    if args.mock or args.navegador:
        print("[+] Abrindo Painel de Agentes no seu navegador...")
        try:
            import webbrowser
            webbrowser.open(url_painel)
            print("  ✔ Navegador aberto em:", url_painel)
        except Exception as e:
            print(f"  [-] Erro ao abrir navegador: {e}")

    print(f"\n[+] Monitorando a cada {args.intervalo}s. Pressione Ctrl+C para encerrar.\n")

    try:
        while True:
            time.sleep(args.intervalo)
            d = ciclo_coleta(terminais, pasta_publica)
            r = d["resumo"]
            hora = datetime.now().strftime("%H:%M:%S")
            msg_k = f" & Kanban {porta_kanban}" if porta_kanban else ""
            print(f"[{hora}] Painel {porta_painel}{msg_k} | {r['total']} agentes | {r['trabalhando']} trabalhando | {r['ociosos']} ociosos", end="\r", flush=True)
    except KeyboardInterrupt:
        print("\n\n[+] Painel finalizado com sucesso.")


if __name__ == "__main__":
    main()

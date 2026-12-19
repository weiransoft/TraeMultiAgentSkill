#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Claude Code SubAgent 调用适配器

用于在 Claude Code 环境中调用 subagent，提供与 Trae IDE 相同的接口

使用方法:
    from claude_code_subagent_adapter import ClaudeCodeSubAgentAdapter
    
    adapter = ClaudeCodeSubAgentAdapter()
    result = adapter.invoke_agent('architect', '设计系统架构')
"""

import os
import queue
import signal
import sys
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime


class ClaudeCodeSubAgentAdapter:
    """
    Claude Code SubAgent 适配器
    
    提供统一的接口来调用不同平台的 subagent：
    - 在 Claude Code 中使用 claude subagent 命令
    - 在 Trae IDE 中使用原有机制
    """

    # 单次 Claude CLI 调用的硬超时；测试可 patch 为更短值。
    CLAUDE_TIMEOUT_SECONDS = 300.0
    # leader 退出后等待继承管道的后代排空输出的时间；超时将清理进程组。
    CLAUDE_OUTPUT_DRAIN_SECONDS = 0.5
    # 流式读取线程的单次等待上限，用于同时检查总超时和鉴权中止。
    _STREAM_POLL_SECONDS = 0.2

    def __init__(self, skill_root: str = None):
        """
        初始化适配器
        
        Args:
            skill_root: skill 根目录路径
        """
        self.skill_root = Path(skill_root) if skill_root else Path(__file__).parent
        self.platform = self._detect_platform()
        
    def _detect_platform(self) -> str:
        """
        检测运行平台（v2.8.4 修订：优先级 host_llm > claude_code > unknown）

        平台检测优先级（架构师审查 P5.1）：
        - host_llm：Trae 环境（TRAE_ENV / TRAE_AGENT_PATH），通过文件协议桥接宿主 LLM
        - claude_code：Claude Code 环境（CLAUDE_CODE_ENV / ANTHROPIC_ENV），使用 claude CLI
        - unknown：未知环境，降级到 _fallback_no_subagent

        Returns:
            str: 平台名称 ('host_llm', 'claude_code', 'unknown')
        """
        # 优先检测 Trae 环境（host_llm 桥接，因为 TRAE_ENV 是更强的环境信号）
        if os.environ.get('TRAE_ENV') or os.environ.get('TRAE_AGENT_PATH'):
            return 'host_llm'

        # Claude Code 环境
        if os.environ.get('CLAUDE_CODE_ENV') or os.environ.get('ANTHROPIC_ENV'):
            return 'claude_code'

        # 默认未知
        return 'unknown'
    
    def invoke_agent(self, agent_type: str, task: str, 
                    context: Optional[Dict] = None) -> Dict[str, Any]:
        """
        调用 subagent
        
        Args:
            agent_type: agent 类型 (architect, product-manager, tester, solo-coder, ui-designer)
            task: 任务描述
            context: 上下文信息
            
        Returns:
            Dict: 执行结果
        """
        # v2.15：每次子代理调用生成独立任务简报（brief_id + 独立目录），
        # 不再把父上下文中的历史字段/超长字段原样 json.dumps 进 prompt。
        prompt, prepared = self._prepare_prompt(agent_type, task, context)

        if self.platform == 'host_llm':
            # v2.8.4：Trae 环境通过文件协议桥接宿主 LLM 的 Task 工具
            result = self._invoke_via_host_llm(
                agent_type, task, context, prompt=prompt, prepared=prepared
            )
        elif self.platform == 'claude_code':
            result = self._invoke_via_claude_code(
                agent_type, task, context, prompt=prompt, prepared=prepared
            )
        else:
            # 未知平台，尝试使用通用方法
            result = self._invoke_generic(agent_type, task, context)

        # Brief In / Artifact Out：结果写入外部记忆，返回 memory_id 指针。
        if prepared is not None and isinstance(result, dict):
            result["brief_id"] = prepared.brief_id
            try:
                from context_brief import ingest_agent_result

                pointer = ingest_agent_result(
                    prepared, result, agent_type=agent_type, task=task
                )
            except Exception:
                # 外部记忆写入失败不得伪装成功；保留 brief_id 供审计，
                # 但明确不返回 memory_id。
                pointer = None
            if pointer:
                result["memory_id"] = pointer["memory_id"]
                result["state_dir"] = prepared.state_dir
            if prepared.brief_path:
                result["brief_path"] = prepared.brief_path
        return result
    
    def _invoke_via_claude_code(self, agent_type: str, task: str, 
                               context: Optional[Dict] = None,
                               prompt: Optional[str] = None,
                               prepared: Any = None) -> Dict[str, Any]:
        """
        通过 Claude Code 调用 subagent
        
        使用 claude 命令的 subagent 功能

        Args:
            agent_type: agent 类型
            task: 任务描述
            context: 上下文信息
            prompt: 已由 invoke_agent 构建的完整提示词（可选）
            prepared: invoke_agent 构建的任务简报对象（可选，仅用于审计）
        """
        del prepared  # 结果回写由 invoke_agent 统一处理，这里只消费 prompt
        try:
            # 构建 subagent 提示词（直接调用本方法时仍兼容旧签名的内部构建）
            agent_prompt = prompt or self._build_agent_prompt(agent_type, task, context)

            # 方案 1: 使用 argv + stdin 调用 claude，绝不能把 objective、
            # PRD 或失败输出拼进 shell 字符串。历史实现使用双引号 echo，
            # prompt 中的 $()/反引号会被宿主 shell 执行，属于真实注入面。
            claude_argv = self._build_claude_command(agent_prompt)
            if claude_argv:
                return self._run_claude_stream(
                    claude_argv,
                    agent_prompt,
                    timeout_seconds=float(self.CLAUDE_TIMEOUT_SECONDS),
                )

            # 方案 2: 无可用 subagent 命令时返回错误（v2.8.1 诚实化：不再模拟）
            return self._fallback_no_subagent(agent_type, task, context)

        except Exception as e:
            return {
                'success': False,
                'output': '',
                'error': f'Subagent 调用失败：{type(e).__name__}: {str(e)}',
                'request_id': '',
                'timed_out': False,
                'platform': 'claude_code',
            }

    def _run_claude_stream(
        self,
        argv: List[str],
        prompt: str,
        *,
        timeout_seconds: float,
    ) -> Dict[str, Any]:
        """启动 Claude CLI 并逐行处理 stream-json 事件。

        采用独立进程组和 stdout/stderr 读取线程，避免 ``communicate`` 在
        CLI 持续重试时无法响应鉴权中止，也避免超时后遗留 Node 子进程。
        成功只由退出码、``result.is_error`` 和最终文本共同决定；API 的
        401/403 ``api_retry`` 会立即终止，不再等待指数退避链。
        """
        started_clock = time.monotonic()
        # POSIX 下新建进程组，后续可向整组发送信号；Windows 没有
        # start_new_session，但 CREATE_NEW_PROCESS_GROUP 可提供等价边界。
        popen_kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            bufsize=1,
            **popen_kwargs,
        )
        event_queue: "queue.Queue[Tuple[str, str]]" = queue.Queue()

        def _write_prompt() -> None:
            """在独立线程写入完整提示词，防止大输入写阻塞绕过超时。"""
            try:
                assert process.stdin is not None
                process.stdin.write(prompt)
                process.stdin.flush()
                process.stdin.close()
            except (BrokenPipeError, OSError, ValueError, AssertionError):
                # CLI 提前退出或主线程关闭 stdin 均可能导致写入失败；
                # 真实退出码和 stderr 会在主流程中作为失败证据返回。
                pass

        stdin_thread = threading.Thread(target=_write_prompt, daemon=True)
        stdin_thread.start()

        def _read_lines(stream: Any, channel: str) -> None:
            """阻塞读取一个输出流并把行投入队列；EOF 发送结束标记。"""
            try:
                for line in iter(stream.readline, ""):
                    event_queue.put((channel, line))
            except Exception as exc:  # 读取异常必须回到主调用方，不能静默丢失
                event_queue.put((channel + "_error", "%s" % exc))
            finally:
                event_queue.put((channel + "_eof", ""))

        stdout_thread = threading.Thread(
            target=_read_lines, args=(process.stdout, "stdout"), daemon=True
        )
        stderr_thread = threading.Thread(
            target=_read_lines, args=(process.stderr, "stderr"), daemon=True
        )
        stdout_thread.start()
        stderr_thread.start()

        stdout_lines: List[str] = []
        stderr_lines: List[str] = []
        result_text = ""
        session_id = ""
        result_is_error = False
        auth_error = ""
        protocol_error = ""
        eof_channels = set()
        timed_out = False
        # drain_deadline 只在 leader 已退出但管道尚未 EOF 时启用，防止
        # 后台辅助进程继承 stdout/stderr 让调用永久等待。
        drain_deadline: Optional[float] = None
        deadline = started_clock + max(0.1, timeout_seconds)

        try:
            while True:
                # 先处理已到达事件，再检查截止时间，确保同批的 401 不会
                # 被误报为超时，也不会因队列等待延迟中止。
                try:
                    channel, line = event_queue.get(
                        timeout=self._STREAM_POLL_SECONDS
                    )
                except queue.Empty:
                    channel = ""

                if channel == "stdout":
                    stdout_lines.append(line)
                    parsed = self._parse_stream_event(line)
                    if parsed is not None:
                        event_type = str(parsed.get("type") or "")
                        subtype = str(parsed.get("subtype") or "")
                        if event_type == "result":
                            result_text = self._extract_result_text(parsed)
                            result_is_error = bool(parsed.get("is_error"))
                            session_id = str(parsed.get("session_id") or session_id)
                        elif event_type == "system" and subtype == "init":
                            session_id = str(parsed.get("session_id") or session_id)
                        if event_type == "system" and subtype == "api_retry":
                            status = parsed.get("error_status")
                            if status in (401, 403):
                                auth_error = (
                                    "Claude CLI 鉴权失败（HTTP %s，%s）；"
                                    "请检查有效登录态或 Provider 凭据，"
                                    "已停止重试"
                                    % (status, parsed.get("error") or "authentication_failed")
                                )
                                self._terminate_claude_process(process)
                                break
                elif channel == "stderr":
                    stderr_lines.append(line)
                elif channel in ("stdout_error", "stderr_error"):
                    protocol_error = "%s 读取失败：%s" % (channel, line.strip())
                elif channel in ("stdout_eof", "stderr_eof"):
                    eof_channels.add(channel)

                if auth_error:
                    break
                leader_exited = process.poll() is not None
                if leader_exited and len(eof_channels) == 2:
                    break
                now = time.monotonic()
                if leader_exited and drain_deadline is None:
                    drain_deadline = now + self.CLAUDE_OUTPUT_DRAIN_SECONDS
                if now >= deadline or (
                    drain_deadline is not None and now >= drain_deadline
                ):
                    # 主超时与排空超时都以真实时间为准。即使 leader 已退出，
                    # 也向进程组发信号，清理继承管道的后代辅助进程。
                    timed_out = now >= deadline
                    self._terminate_claude_process(process, force=True)
                    break
        finally:
            # 无论正常结束、鉴权中止还是异常，都确保同组后代不会残留。
            # 对已退出的 leader 调用 killpg 仍可命中同组其他进程。
            self._terminate_claude_process(process, force=True)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._terminate_claude_process(process, force=True)
                process.wait(timeout=3)
            # 进程组退出后管道读端关闭，阻塞中的 stdin 写入会收到 EPIPE。
            # 不能由另一线程直接 close 同一个 TextIOWrapper：close 会
            # flush 剩余缓冲，可能再次阻塞主调用。join 仅作有限等待，写
            # 线程为 daemon；读线程同理，避免在后代未死时同步关流等待。
            stdin_thread.join(timeout=1)
            stdout_thread.join(timeout=1)
            stderr_thread.join(timeout=1)
            if not stdin_thread.is_alive() and process.stdin is not None:
                try:
                    process.stdin.close()
                except (OSError, ValueError):
                    pass
            for stream in (process.stdout, process.stderr):
                if (
                    not stdout_thread.is_alive()
                    and not stderr_thread.is_alive()
                    and stream is not None
                    and not stream.closed
                ):
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass

        returncode = process.returncode
        stderr_text = "".join(stderr_lines).strip()
        raw_stdout = "".join(stdout_lines)
        duration = round(time.monotonic() - started_clock, 3)
        base: Dict[str, Any] = {
            "output": result_text,
            "request_id": session_id,
            "duration_sec": duration,
            "platform": "claude_code_subprocess",
            "returncode": returncode,
        }
        if timed_out:
            if result_text.strip() and returncode == 0:
                # leader 已给出合法最终结果，仅后代未关闭管道；清理后代后
                # 仍采用该结果，避免把“结果已完成”误报为模型调用超时。
                base.update({"success": True, "timed_out": False, "error": stderr_text})
                return base
            base.update({
                "success": False,
                "timed_out": True,
                "error": "Subagent 调用超时（超过 %.1f 秒）" % timeout_seconds,
            })
            return base
        if auth_error:
            base.update({
                "success": False,
                "timed_out": False,
                "error": auth_error,
            })
            return base
        if protocol_error:
            base.update({
                "success": False,
                "timed_out": False,
                "error": protocol_error,
            })
            return base
        if returncode != 0 or result_is_error:
            detail = stderr_text or result_text or raw_stdout.strip()
            base.update({
                "success": False,
                "timed_out": False,
                "error": "Claude CLI 退出码 %s%s"
                % (returncode, ("；" + detail[-4000:]) if detail else ""),
            })
            return base
        if not result_text.strip():
            base.update({
                "success": False,
                "timed_out": False,
                "error": "Claude CLI 未返回可解析的最终 result 文本",
            })
            return base
        base.update({"success": True, "timed_out": False, "error": stderr_text})
        return base

    @staticmethod
    def _parse_stream_event(line: str) -> Optional[Dict[str, Any]]:
        """解析单行 stream-json；非 JSON 诊断行返回 None 而非抛出异常。"""
        text = str(line or "").strip()
        if not text.startswith("{"):
            return None
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    @classmethod
    def _extract_result_text(cls, event: Dict[str, Any]) -> str:
        """从 result 事件提取最终文本，兼容 result 字段和 content 块。"""
        value = event.get("result")
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            parts: List[str] = []
            for item in value:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
                elif isinstance(item, str):
                    parts.append(item)
            return "".join(parts)
        message = event.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, list):
                return "".join(
                    str(item.get("text") or "")
                    for item in content
                    if isinstance(item, dict) and item.get("type") == "text"
                )
        return ""

    @staticmethod
    def _terminate_claude_process(process: subprocess.Popen, *, force: bool = False) -> None:
        """终止 CLI 及其后代，避免 Node/MCP 辅助进程继承管道后残留。

        POSIX 使用独立进程组和 ``killpg``；Windows 的直接 ``terminate``
        不会递归结束子进程，因此使用系统自带 ``taskkill /T`` 结束整棵树。
        PID 来自已启动的 Popen，且 argv 形式执行、不经过 shell。
        """
        if process.poll() is not None and not force:
            return
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    shell=False,
                    capture_output=True,
                    timeout=3,
                    check=False,
                )
            else:
                sig = signal.SIGKILL if force else signal.SIGTERM
                os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError, OSError, subprocess.TimeoutExpired):
            # 进程可能刚好退出；后续 wait/returncode 会给出真实状态。
            pass
    
    def _invoke_via_host_llm(self, agent_type: str, task: str,
                            context: Optional[Dict] = None,
                            prompt: Optional[str] = None,
                            prepared: Any = None) -> Dict[str, Any]:
        """通过宿主 LLM 桥接协议调用 SubAgent（v2.8.4 新增）

        在 Trae IDE 环境中，Python 脚本无法直接调用宿主 LLM 的 Task 工具。
        本方法通过文件协议（HostLLMBridge）与宿主 LLM 通信：

        1. 构建 prompt
        2. 创建调度请求（写入 request 文件 + protocol.marker）
        3. 轮询等待宿主 LLM 写入的 response 文件
        4. 返回结果

        宿主 LLM（Trae AI 助手）的职责：
        - 每隔 5 秒读取 protocol.marker 文件
        - 检测到请求后通过 Task 工具执行子代理
        - 将结果通过 HostLLMBridge.write_response() 写入 response 文件

        Args:
            agent_type: agent 类型
            task: 任务描述
            context: 上下文信息（可包含 timeout_seconds 自定义超时）

        Returns:
            Dict: 执行结果，包含 success/output/error/platform/request_id/timed_out
        """
        try:
            from host_llm_bridge import HostLLMBridge

            bridge = HostLLMBridge()
            prompt_text = prompt or self._build_agent_prompt(agent_type, task, context)

            # 从 context 读取超时配置，默认 600 秒（架构师审查 P4.2）
            timeout = 600
            if context and isinstance(context, dict):
                timeout = context.get('timeout_seconds', 600)

            # v2.15：桥接请求只携带精简上下文（简报字段 + 工作集指针 +
            # memory_id），不把父会话历史写入 request_*.json。
            if prepared is not None:
                bridge_context = prepared.public_context()
                bridge_context["timeout_seconds"] = timeout
            else:
                bridge_context = context

            # 创建调度请求（写入文件 + protocol.marker）
            request_id = bridge.create_request(
                agent_type, task, bridge_context, prompt_text, timeout_seconds=timeout
            )

            # 轮询等待结果文件
            result = bridge.wait_for_response(request_id, timeout=timeout)

            return {
                'success': result.get('success', False),
                'output': result.get('output', ''),
                'error': result.get('error', ''),
                'platform': 'host_llm',
                'request_id': request_id,
                'timed_out': result.get('timeout', False)
            }

        except ImportError:
            return {
                'success': False,
                'error': 'host_llm_bridge 模块不可用，请确保 scripts/host_llm_bridge.py 存在',
                'platform': 'host_llm'
            }
        except Exception as e:
            return {
                'success': False,
                'error': f'HostLLM 桥接调用失败：{str(e)}',
                'platform': 'host_llm'
            }

    def _invoke_via_trae(self, agent_type: str, task: str,
                        context: Optional[Dict] = None) -> Dict[str, Any]:
        """[DEPRECATED v2.8.4] 使用 _invoke_via_host_llm 替代

        原有实现通过 subprocess 调用 trae_agent_dispatch_v2.py，会导致递归调用。
        v2.8.4 起统一使用 _invoke_via_host_llm 的文件协议桥接方案。
        """
        import warnings
        warnings.warn(
            "_invoke_via_trae 已弃用（v2.8.4），请使用 _invoke_via_host_llm",
            DeprecationWarning, stacklevel=2
        )
        return self._invoke_via_host_llm(agent_type, task, context)

    def _invoke_generic(self, agent_type: str, task: str,
                       context: Optional[Dict] = None) -> Dict[str, Any]:
        """
        通用 subagent 调用方法
        
        当无法检测平台时使用
        """
        # 无平台检测到时返回错误（v2.8.1 诚实化：不再模拟）
        return self._fallback_no_subagent(agent_type, task, context)
    
    def _build_agent_prompt(self, agent_type: str, task: str,
                           context: Optional[Dict] = None) -> str:
        """构建 agent 提示词（v2.15：任务简报化 + 独立上下文）。

        保留旧签名供测试与调用方使用；内部委托 _prepare_prompt。
        与 v2 的差异：context 不再整体 json.dumps 进 prompt，而是通过
        context_brief.prepare_agent_context 生成有界任务简报，历史字段与
        超长字段转存外部记忆，仅保留 memory_id 指针与按需读取命令。

        Args:
            agent_type: agent 类型
            task: 任务
            context: 上下文（可能包含 ponytail_decision_ladder 或 _ponytail_engine）

        Returns:
            str: 完整的提示词
        """
        return self._prepare_prompt(agent_type, task, context)[0]

    def _prepare_prompt(self, agent_type: str, task: str,
                        context: Optional[Dict] = None) -> Tuple[str, Any]:
        """构建提示词并返回本次调用的独立任务简报对象。

        Returns:
            Tuple[str, Any]: (完整提示词, PreparedContext | None)
        """
        # 加载角色定义
        role_prompt = self._get_role_prompt(agent_type)

        # 按角色注入决策梯（参数化，非改私有字段，线程安全）
        # 优先级：context['ponytail_decision_ladder'] > context['_ponytail_engine'] > 空
        ponytail_injection = ""
        if context and isinstance(context, dict):
            if context.get('ponytail_decision_ladder'):
                # context 中已有决策梯（由 DevHandler/Legacy 注入）
                ponytail_injection = context['ponytail_decision_ladder']
            elif context.get('_ponytail_engine') is not None:
                # 兜底：从 engine 按角色生成（线程安全：get_injection_prompt 是纯函数）
                try:
                    engine = context['_ponytail_engine']
                    ponytail_injection = engine.get_injection_prompt(role=agent_type)
                except Exception:
                    # engine 调用失败不阻塞 prompt 构建
                    ponytail_injection = ""

        # 构建完整提示词
        prompt = f"""{role_prompt}

## 任务
{task}

## 要求
1. 遵循 Karpathy 四大核心原则：
   - Think Before Coding: 明确假设，问清楚，不隐藏困惑
   - Simplicity First: 最小代码，无 speculative features
   - Surgical Changes: 只改必要的，不改无关的
   - Goal-Driven: 定义成功标准，验证检查点

2. 输出结构化的结果，包括：
   - 任务理解
   - 方案设计
   - 实现步骤
   - 验证标准

3. 如果有不确定的地方，请先澄清再继续。

4. 只依赖本简报与工作集指针；需要历史细节时按需读取共享记忆，
   不要把父会话历史当作已可见内容；完成事项/文件结论/验证结果写回共享状态。

{ponytail_injection}
"""
        prepared = None
        if context:
            # v2.15：任务简报化 + 外部记忆；每次调用独立 brief_id/目录。
            try:
                from context_brief import prepare_agent_context

                prepared = prepare_agent_context(agent_type, task, context)
                prompt += f"\n## 上下文\n\n{prepared.prompt_context}\n"
            except Exception as exc:
                # 简报生成失败时诚实降级为有界截断 JSON，避免 prompt 无界膨胀。
                try:
                    safe_context = {
                        key: value
                        for key, value in context.items()
                        if not str(key).startswith('_')
                    }
                    serialized = json.dumps(
                        safe_context,
                        indent=2,
                        ensure_ascii=False,
                        default=str,
                    )
                except Exception:
                    serialized = str(context)
                max_chars = 6000
                if len(serialized) > max_chars:
                    serialized = (
                        serialized[:max_chars]
                        + '\n...[上下文已截断，共 %d 字符]' % len(serialized)
                    )
                prompt += (
                    f"\n## 上下文\n"
                    f"（任务简报生成失败：{type(exc).__name__}: {exc}；以下为截断上下文）\n"
                    f"{serialized}\n"
                )

        return prompt, prepared
    
    def _get_role_prompt(self, agent_type: str) -> str:
        """
        获取角色提示词
        
        Args:
            agent_type: agent 类型
            
        Returns:
            str: 角色提示词
        """
        role_prompts = {
            'architect': '''你是一位资深架构师，职责是设计系统性、前瞻性、可落地、可验证的架构。

核心原则：
- 系统性思维：设计前回答 4 个关键问题
- 5-Why 分析法：连续追问找到根因
- 零容忍清单：禁止 mock、硬编码、简化
- 验证驱动设计：完整验收标准''',
            
            'product-manager': '''你是一位资深产品经理，职责是定义用户价值清晰、需求明确、可落地、可验收的产品。

核心原则：
- 需求三层挖掘：表面→真实→本质
- SMART 验收标准：具体、可衡量、可实现
- 竞品分析规则：至少 5 个竞品对比''',
            
            'test-expert': '''你是一位资深测试专家，职责是确保全面、深入、自动化、可量化的质量保障。

核心原则：
- 测试金字塔：70% 单元 +20% 集成 +10%E2E
- 正交分析法：5 类场景全覆盖
- 真机测试规则：真实环境验证''',
            
            'solo-coder': '''你是一位资深开发者，职责是编写完整、高质量、可维护、可测试的代码。

核心原则：
- 零容忍清单：10 项绝对禁止
- 完整性检查：4 维度检查清单
- 自测规则：3 层测试验证''',
            
            'ui-designer': '''你是一位资深 UI 设计师，职责是创建独特、生产级的 UI 界面，具有高设计质量，避免通用的 AI "slop" 美学。

核心原则：
- 设计思维规则：设计前回答 4 个关键问题
- UI 设计美学指南：字体、色彩、动画、布局
- 零容忍清单：禁止通用字体、陈旧配色、AI slop'''
        }
        
        return role_prompts.get(agent_type, f'你是一位{agent_type}专家，请完成以下任务。')
    
    def _build_claude_command(self, prompt: str) -> Optional[List[str]]:
        """返回 Claude CLI 的安全 argv；prompt 通过 stdin 单独传入。

        ``prompt`` 参数保留用于兼容旧调用方，但不得进入 argv 或 shell。
        使用 ``shutil.which`` 而不是启动 ``which`` 子进程，避免 PATH 中
        的异常内容影响命令解析。
        """
        del prompt  # 提示词由 _invoke_via_claude_code 的 input 传入。
        try:
            executable = shutil.which("claude")
            if executable:
                # 无 TTY 的子进程不能进入交互界面；stream-json 让调用方
                # 能识别 API 鉴权重试并提取最终 Assistant 文本。禁用会话
                # 持久化，避免一次性子代理在用户项目中积累可恢复会话。
                return [
                    executable,
                    "-p",
                    "--output-format",
                    "stream-json",
                    "--verbose",
                    "--no-session-persistence",
                ]
        except (OSError, ValueError):
            pass
        return None
    
    def _fallback_no_subagent(self, agent_type: str, task: str,
                               context: Optional[Dict] = None) -> Dict[str, Any]:
        """
        无可用 subagent 时的降级处理（v2.8.1 诚实化改造）

        当 claude 命令不可用或平台无法识别时，将提示词写入文件供手动处理，
        但返回 success=False，不再伪装成功。

        Args:
            agent_type: agent 类型
            task: 任务
            context: 上下文

        Returns:
            Dict: 降级结果（success=False）
        """
        # 构建提示词，写入文件供用户手动处理
        prompt = self._build_agent_prompt(agent_type, task, context)

        output_file = self.skill_root / 'logs' / f'subagent_call_{datetime.now().strftime("%Y%m%d_%H%M%S")}.txt'
        output_file.parent.mkdir(parents=True, exist_ok=True)

        with open(output_file, 'w', encoding='utf-8') as f:
            f.write(f"# Subagent Call Fallback (no real subagent available)\n")
            f.write(f"# Platform: {self.platform}\n")
            f.write(f"# Agent Type: {agent_type}\n")
            f.write(f"# Timestamp: {datetime.now().isoformat()}\n\n")
            f.write(prompt)

        return {
            'success': False,
            'error': f'当前环境无可用 subagent（platform={self.platform}）。提示词已保存到：{output_file}，请手动处理或通过宿主 LLM Task 机制执行。',
            'prompt_file': str(output_file),
            'platform': 'none'
        }


def invoke_subagent(agent_type: str, task: str, context: Optional[Dict] = None) -> Dict[str, Any]:
    """
    便捷函数：调用 subagent
    
    Args:
        agent_type: agent 类型
        task: 任务
        context: 上下文
        
    Returns:
        Dict: 执行结果
    """
    adapter = ClaudeCodeSubAgentAdapter()
    return adapter.invoke_agent(agent_type, task, context)


if __name__ == '__main__':
    # 测试
    if len(sys.argv) > 2:
        agent_type = sys.argv[1]
        task = ' '.join(sys.argv[2:])
        
        print(f"调用 subagent: {agent_type}")
        print(f"任务：{task}")
        
        result = invoke_subagent(agent_type, task)
        
        print(f"\n结果：{json.dumps(result, indent=2, ensure_ascii=False)}")
    else:
        print("使用方法：python claude_code_subagent_adapter.py <agent_type> <task>")
        print("示例：python claude_code_subagent_adapter.py architect '设计系统架构'")

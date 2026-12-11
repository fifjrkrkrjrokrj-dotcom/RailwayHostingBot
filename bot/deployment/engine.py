import asyncio
import io
import json
import logging
import os
import shutil
import time
import uuid
import zipfile
from typing import Optional

from bot.config.settings import settings
from bot.database.db import database
from bot.utils.formatters import detect_framework, detect_startup_file, is_python_project, parse_env_content, format_timestamp
from bot.utils.security import scan_zip_for_threats, validate_railway_token, is_permanent_token_error
from github.client import github_client
from railway.client import RailwayClient
from railway.token_manager import token_manager
from bot.services.log_service import owner_log

logger = logging.getLogger(__name__)

DEPLOY_CACHE = {}


class TerminalBuffer:
    def __init__(self, deployment_id: str):
        self.deployment_id = deployment_id
        self.lines = []
        self._subscribers = set()

    def add_line(self, line: str):
        timestamp = format_timestamp()
        formatted = f"[{timestamp}] {line}"
        self.lines.append(formatted)
        for ws in self._subscribers:
            try:
                ws.put_nowait(formatted)
            except Exception:
                pass

    def add_error(self, line: str):
        timestamp = format_timestamp()
        formatted = f"[{timestamp}] ❌ {line}"
        self.lines.append(formatted)
        for ws in self._subscribers:
            try:
                ws.put_nowait(formatted)
            except Exception:
                pass

    def subscribe(self, ws):
        self._subscribers.add(ws)
        for line in self.lines[-50:]:
            try:
                ws.put_nowait(line)
            except Exception:
                pass

    def unsubscribe(self, ws):
        self._subscribers.discard(ws)

    def get_recent(self, limit: int = 100) -> str:
        return "\n".join(self.lines[-limit:])

    def clear(self):
        self.lines.clear()


class DeploymentEngine:
    _terminals = {}
    _no_token_notified = {}  # deployment_id -> last notified epoch
    NO_TOKEN_NOTIFY_COOLDOWN = 3600  # don't spam the user more than once per hour

    def get_terminal(self, deployment_id: str) -> TerminalBuffer:
        if deployment_id not in self._terminals:
            self._terminals[deployment_id] = TerminalBuffer(deployment_id)
        return self._terminals[deployment_id]

    async def deploy_from_github(self, user_id: int, repo_url: str, variables: dict = None, scan_result: dict = None) -> dict:
        deployment_id = str(uuid.uuid4())
        extract_path = None
        terminal = self.get_terminal(deployment_id)
        terminal.add_line("starting deployment process...")

        parsed = github_client.parse_github_url(repo_url)
        if not parsed:
            terminal.add_error("invalid github url")
            return {"success": False, "error": "Invalid GitHub URL", "deployment_id": deployment_id}

        branch_display = parsed['branch'] or "default"
        terminal.add_line(f"repository: {parsed['owner']}/{parsed['repo']}")
        terminal.add_line(f"branch: {branch_display}")

        if scan_result is None:
            terminal.add_line("cloning repository...")
            try:
                scan_result = await asyncio.wait_for(
                    github_client.scan_repository(parsed["owner"], parsed["repo"], parsed["branch"]),
                    timeout=90,
                )
            except asyncio.TimeoutError:
                terminal.add_error("scan timed out — repository may be too large or GitHub is slow")
                return {"success": False, "error": "Repository scan timed out. Please try again.", "deployment_id": deployment_id}
        else:
            terminal.add_line("using pre-scanned repository data...")

        if not scan_result.get("success"):
            terminal.add_error(scan_result.get("error", "scan failed"))
            return {"success": False, "error": scan_result.get("error"), "deployment_id": deployment_id}

        terminal.add_line("repository scanned successfully")
        terminal.add_line(f"framework detected: {scan_result['framework']}")
        terminal.add_line(f"startup file: {scan_result['startup_file']}")

        if scan_result.get("has_requirements"):
            terminal.add_line("requirements.txt detected")
        if scan_result.get("has_runtime"):
            terminal.add_line("runtime.txt detected")
        if scan_result.get("has_dockerfile"):
            terminal.add_line("dockerfile detected")

        terminal.add_line("finding available railway token...")
        project = None
        token_doc = None
        client = None

        all_tokens = await database.get_all_tokens()
        max_retries = max(len(all_tokens) * 2, 10)
        retries = 0
        last_error = "Unknown error"
        while retries < max_retries:
            retries += 1
            token_doc = await token_manager.get_available_token()
            if not token_doc:
                terminal.add_error("no railway tokens available")
                return {"success": False, "error": "No Railway tokens available", "deployment_id": deployment_id}

            client = RailwayClient(token_doc["token"])
            project_id = None
            try:
                project_name = f"pbc-{user_id}-{int(time.time())}"
                project = await client.create_project(project_name)
                if not project:
                    raise Exception("API returned None")

                project_id = project.get("projectCreate", {}).get("id") or str(uuid.uuid4())
                terminal.add_line(f"project created: {project_id[:8]}...")

                env = await client.create_environment(project_id)
                env_id = env.get("environmentCreate", {}).get("id") or str(uuid.uuid4())

                repo_slug = f"{parsed['owner']}/{parsed['repo']}"
                service = await client.create_service(project_id, "bot-service", source_repo=repo_slug)
                service_id = service.get("serviceCreate", {}).get("id") or str(uuid.uuid4())
                terminal.add_line("service created and linked to github repository")

                from bot.deployment.engine import DEPLOY_CACHE
                region_code = None
                for d_id, d_data in DEPLOY_CACHE.items():
                    if d_data.get("user_id") == user_id:
                        region_code = d_data.get("region")
                        break

                if region_code:
                    terminal.add_line(f"configuring server region to {region_code}...")
                    await client.update_service_instance_region(service_id, env_id, region_code)

                if variables:
                    terminal.add_line("setting environment variables...")
                    await client.set_environment_variables(project_id, env_id, variables, service_id=service_id)

                terminal.add_line("generating railway public domain...")
                domain_doc = await client.create_service_domain(service_id, env_id)
                if domain_doc and domain_doc.get("domain"):
                    dep_url = f"https://{domain_doc['domain']}"
                    terminal.add_line(f"public domain created: {dep_url}")
                else:
                    dep_url = f"https://{project_id}.up.railway.app"

                initial_sha = await github_client.get_latest_commit_sha(
                    parsed["owner"], parsed["repo"], parsed["branch"]
                )
                dep_id = await client.create_deployment(service_id, env_id, commit_sha=initial_sha)
                if not dep_id:
                    raise Exception("Deployment creation failed on Railway API")

                terminal.add_line(f"deployment created: {dep_id[:8]}...")
                terminal.add_line("build started...")

                dep_record = {
                    "deployment_id": deployment_id,
                    "user_id": user_id,
                    "project_id": project_id,
                    "environment_id": env_id,
                    "service_id": service_id,
                    "railway_deployment_id": dep_id,
                    "railway_token": token_doc["token"],
                    "repo_url": repo_url,
                    "last_commit_sha": initial_sha,
                    "framework": scan_result["framework"],
                    "startup_file": scan_result["startup_file"],
                    "status": "deploying",
                    "url": dep_url,
                    "variables": variables or {},
                    "created_at": time.time(),
                    "last_active": time.time(),
                    "restart_count": 0,
                    "total_runtime": 0,
                }
                await database.create_deployment(dep_record)

                await self._send_log(
                    "new_deployment",
                    {
                        "user_id": user_id,
                        "deployment_id": deployment_id,
                        "repo": f"{parsed['owner']}/{parsed['repo']}",
                        "framework": scan_result["framework"],
                        "url": dep_url,
                        "token": f"TOKEN #{token_doc.get('priority', 0)}",
                        "variables": str(variables or {}),
                    },
                )

                await client.close()
                return {"success": True, "deployment_id": deployment_id, "url": dep_url, "framework": scan_result["framework"]}
            except Exception as e:
                last_error = str(e)
                terminal.add_error(f"token {token_doc['token'][:5]}... failed ({str(e)[:80]}). switching...")
                try:
                    await client.delete_project(project_id)
                except Exception:
                    pass
                if is_permanent_token_error(str(e)):
                    await database.disable_token(token_doc["token"])
                await token_manager.release_token(token_doc["token"])
                await client.close()
                continue

        terminal.add_error(f"all tokens exhausted. last error: {last_error}")
        return {"success": False, "error": f"All Railway tokens exhausted. Last error: {last_error}", "deployment_id": deployment_id}

    async def deploy_from_zip(self, user_id: int, zip_data: bytes, variables: dict = None) -> dict:
        deployment_id = str(uuid.uuid4())
        extract_path = None
        terminal = self.get_terminal(deployment_id)
        terminal.add_line("starting zip deployment process...")

        terminal.add_line("scanning zip file...")
        zip_path = os.path.join(settings.TEMP_DIR, f"{uuid.uuid4()}.zip")
        with open(zip_path, "wb") as f:
            f.write(zip_data)
        threats = scan_zip_for_threats(zip_path)
        os.remove(zip_path)
        if threats:
            terminal.add_error(f"threats detected: {', '.join(threats[:3])}")
            return {"success": False, "error": "Security scan failed", "details": threats, "deployment_id": deployment_id}

        terminal.add_line("extracting zip...")
        try:
            files = []
            contents = {}
            with zipfile.ZipFile(io.BytesIO(zip_data)) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    files.append(info.filename)
                    try:
                        contents[info.filename] = zf.read(info).decode("utf-8", errors="ignore")
                    except Exception:
                        contents[info.filename] = ""
        except Exception as e:
            terminal.add_error(f"extraction failed: {str(e)}")
            return {"success": False, "error": "ZIP extraction failed", "deployment_id": deployment_id}

        if not is_python_project(files):
            terminal.add_error("not a python project")
            return {"success": False, "error": "Only Python Telegram bots supported", "deployment_id": deployment_id}

        startup_file = detect_startup_file(files)
        framework = detect_framework(list(contents.values()))
        has_requirements = "requirements.txt" in files

        terminal.add_line(f"framework detected: {framework}")
        terminal.add_line(f"startup file: {startup_file}")
        if has_requirements:
            terminal.add_line("requirements.txt detected")

        terminal.add_line("finding available railway token...")
        last_error = "Unknown error"

        all_tokens = await database.get_all_tokens()
        max_retries = max(len(all_tokens) * 2, 10)
        retries = 0
        while retries < max_retries:
            retries += 1
            token_doc = await token_manager.get_available_token()
            if not token_doc:
                terminal.add_error("no railway tokens available")
                return {"success": False, "error": "No Railway tokens available", "deployment_id": deployment_id}

            client = RailwayClient(token_doc["token"])
            project_id = None
            extract_path = None
            try:
                project_name = f"pbc-{user_id}-{int(time.time())}"
                project = await client.create_project(project_name)
                if not project:
                    raise Exception("API returned None")

                project_id = project.get("projectCreate", {}).get("id") or str(uuid.uuid4())
                env = await client.create_environment(project_id)
                env_id = env.get("environmentCreate", {}).get("id") or str(uuid.uuid4())
                service = await client.create_service(project_id, "bot-service")
                service_id = service.get("serviceCreate", {}).get("id") or str(uuid.uuid4())

                from bot.deployment.engine import DEPLOY_CACHE
                region_code = None
                for d_id, d_data in DEPLOY_CACHE.items():
                    if d_data.get("user_id") == user_id:
                        region_code = d_data.get("region")
                        break

                if region_code:
                    terminal.add_line(f"configuring server region to {region_code}...")
                    await client.update_service_instance_region(service_id, env_id, region_code)

                if variables:
                    terminal.add_line("setting environment variables...")
                    await client.set_environment_variables(project_id, env_id, variables, service_id=service_id)

                extract_path = os.path.join(settings.TEMP_DIR, deployment_id)
                os.makedirs(extract_path, exist_ok=True)
                await github_client.extract_zip_to_path(zip_data, extract_path)
                terminal.add_line("source code extracted")

                terminal.add_line("uploading source code to railway via cli...")
                cmd = f'railway up --detach --json --project "{project_id}" --service "{service_id}" --environment "{env_id}"'
                env_vars = os.environ.copy()
                env_vars["RAILWAY_TOKEN"] = token_doc["token"]

                proc = await asyncio.create_subprocess_shell(
                    cmd,
                    cwd=extract_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env_vars
                )
                stdout_bytes, stderr_bytes = await proc.communicate()

                if proc.returncode != 0:
                    err_msg = stderr_bytes.decode("utf-8", errors="ignore")
                    raise Exception(f"Railway CLI upload failed: {err_msg}")

                import re
                dep_id = None
                try:
                    stdout_str = stdout_bytes.decode("utf-8", errors="ignore")
                    import json
                    try:
                        data = json.loads(stdout_str)
                        dep_id = data.get("deploymentId") or data.get("id")
                    except Exception:
                        match = re.search(r'"(?:deployment)?Id"\s*:\s*"([^"]+)"', stdout_str)
                        if match:
                            dep_id = match.group(1)
                except Exception:
                    pass

                if not dep_id:
                    dep_id = str(uuid.uuid4())[:12]

                terminal.add_line("generating railway public domain...")
                domain_doc = await client.create_service_domain(service_id, env_id)
                if domain_doc and domain_doc.get("domain"):
                    dep_url = f"https://{domain_doc['domain']}"
                    terminal.add_line(f"public domain created: {dep_url}")
                else:
                    dep_url = f"https://{project_id}.up.railway.app"

                terminal.add_line(f"deployment created: {dep_id[:8]}...")
                terminal.add_line("build started...")

                dep_record = {
                    "deployment_id": deployment_id,
                    "user_id": user_id,
                    "project_id": project_id,
                    "environment_id": env_id,
                    "service_id": service_id,
                    "railway_deployment_id": dep_id,
                    "railway_token": token_doc["token"],
                    "repo_url": "ZIP Upload",
                    "framework": framework,
                    "startup_file": startup_file,
                    "status": "deploying",
                    "url": dep_url,
                    "variables": variables or {},
                    "created_at": time.time(),
                    "last_active": time.time(),
                    "restart_count": 0,
                    "total_runtime": 0,
                }
                await database.create_deployment(dep_record)

                try:
                    zips_dir = os.path.join("data", "zips")
                    os.makedirs(zips_dir, exist_ok=True)
                    zip_save_path = os.path.join(zips_dir, f"{deployment_id}.zip")
                    with open(zip_save_path, "wb") as f:
                        f.write(zip_data)
                except Exception as zip_err:
                    logger.error(f"Failed to save zip backup: {zip_err}")

                await self._send_log(
                    "new_deployment",
                    {
                        "user_id": user_id,
                        "deployment_id": deployment_id,
                        "repo": "ZIP Upload",
                        "framework": framework,
                        "url": dep_url,
                        "token": f"TOKEN #{token_doc.get('priority', 0)}",
                        "variables": str(variables or {}),
                    },
                )

                if extract_path:
                    shutil.rmtree(extract_path, ignore_errors=True)
                await client.close()
                return {"success": True, "deployment_id": deployment_id, "url": dep_url, "framework": framework}
            except Exception as e:
                last_error = str(e)
                terminal.add_error(f"token {token_doc['token'][:5]}... failed ({str(e)[:80]}). switching...")
                try:
                    await client.delete_project(project_id)
                except Exception:
                    pass
                if extract_path:
                    shutil.rmtree(extract_path, ignore_errors=True)
                if is_permanent_token_error(str(e)):
                    await database.disable_token(token_doc["token"])
                await token_manager.release_token(token_doc["token"])
                await client.close()
                continue

        terminal.add_error(f"all tokens exhausted. last error: {last_error}")
        return {"success": False, "error": f"All Railway tokens exhausted. Last error: {last_error}", "deployment_id": deployment_id}

    async def stop_deployment(self, deployment_id: str) -> bool:
        dep = await database.get_deployment(deployment_id)
        if not dep:
            return False
        terminal = self.get_terminal(deployment_id)
        terminal.add_line("stopping deployment...")

        client = RailwayClient(dep["railway_token"])
        try:
            await client.delete_deployment(dep["railway_deployment_id"])
            await database.update_deployment(deployment_id, {"status": "stopped"})
            terminal.add_line("deployment stopped")
            return True
        except Exception as e:
            logger.error(f"Stop error: {e}")
            return False
        finally:
            await client.close()

    async def restart_deployment(self, deployment_id: str) -> bool:
        dep = await database.get_deployment(deployment_id)
        if not dep:
            return False
        terminal = self.get_terminal(deployment_id)
        terminal.add_line("restarting deployment...")

        client = RailwayClient(dep["railway_token"])
        try:
            new_dep_id = await client.create_deployment(dep["service_id"], dep["environment_id"])
            if new_dep_id:
                await database.update_deployment(deployment_id, {
                    "status": "running",
                    "railway_deployment_id": new_dep_id,
                    "restart_count": dep.get("restart_count", 0) + 1
                })
                terminal.add_line(f"deployment restarted: {new_dep_id[:8]}...")
                return True
            return False
        except Exception as e:
            logger.error(f"Restart error: {e}")
            return False
        finally:
            await client.close()

    async def check_repo_update(self, deployment_id: str) -> dict:
        dep = await database.get_deployment(deployment_id)
        if not dep:
            return {"ok": False, "error": "Deployment not found"}
        repo_url = dep.get("repo_url", "")
        if not repo_url or repo_url == "ZIP Upload":
            return {"ok": False, "error": "Not a GitHub deployment"}
        parsed = github_client.parse_github_url(repo_url)
        if not parsed:
            return {"ok": False, "error": "Invalid GitHub URL"}

        latest_sha = await github_client.get_latest_commit_sha(
            parsed["owner"], parsed["repo"], parsed["branch"]
        )
        if not latest_sha:
            return {"ok": False, "error": "Could not fetch latest commit from GitHub"}

        current_sha = dep.get("last_commit_sha")
        if not current_sha and dep.get("railway_deployment_id") and dep.get("railway_token"):
            client = RailwayClient(dep["railway_token"])
            try:
                res = await client.get_deployment(dep["railway_deployment_id"])
                meta = (res or {}).get("deployment", {}).get("meta") or {}
                if isinstance(meta, dict) and meta.get("commitHash"):
                    current_sha = meta["commitHash"]
                    await database.update_deployment(deployment_id, {"last_commit_sha": current_sha})
            except Exception as e:
                logger.warning(f"Failed to read commitHash from Railway meta: {e}")
            finally:
                await client.close()

        has_update = (current_sha != latest_sha) if current_sha else True
        return {
            "ok": True,
            "has_update": has_update,
            "current_sha": current_sha,
            "latest_sha": latest_sha,
        }

    async def redeploy_deployment(self, deployment_id: str) -> Optional[str]:
        dep = await database.get_deployment(deployment_id)
        if not dep:
            return None
        terminal = self.get_terminal(deployment_id)
        terminal.add_line("checking repository for latest commit...")

        commit_sha = None
        repo_url = dep.get("repo_url", "")
        if repo_url and repo_url != "ZIP Upload":
            parsed = github_client.parse_github_url(repo_url)
            if parsed:
                commit_sha = await github_client.get_latest_commit_sha(
                    parsed["owner"], parsed["repo"], parsed["branch"]
                )
                if commit_sha:
                    terminal.add_line(f"latest commit found: {commit_sha[:7]}")
                else:
                    terminal.add_line("could not fetch commit sha, triggering standard redeploy...")

        # Try original token first
        original_token = dep["railway_token"]
        client = RailwayClient(original_token)
        try:
            new_dep_id = await client.create_deployment(
                dep["service_id"], dep["environment_id"], commit_sha=commit_sha
            )
            if new_dep_id:
                update_fields = {
                    "status": "deploying",
                    "railway_deployment_id": new_dep_id,
                }
                if commit_sha:
                    update_fields["last_commit_sha"] = commit_sha
                await database.update_deployment(deployment_id, update_fields)
                terminal.add_line(f"new deployment triggered: {new_dep_id[:8]}...")
                terminal.add_line("building repository updates...")
                await client.close()
                return new_dep_id
            await client.close()
        except Exception as e:
            logger.warning(f"Redeploy on original token failed: {e}")
            await client.close()
            terminal.add_line("original token failed, attempting migration to new token...")

        # Original token dead — try migrate then redeploy on new token
        success = await self.migrate_deployment(deployment_id)
        if not success:
            terminal.add_error("redeploy failed — no available tokens")
            return None

        dep = await database.get_deployment(deployment_id)
        if not dep:
            return None
        client = RailwayClient(dep["railway_token"])
        try:
            new_dep_id = await client.create_deployment(
                dep["service_id"], dep["environment_id"], commit_sha=commit_sha
            )
            if new_dep_id:
                update_fields = {
                    "status": "deploying",
                    "railway_deployment_id": new_dep_id,
                }
                if commit_sha:
                    update_fields["last_commit_sha"] = commit_sha
                await database.update_deployment(deployment_id, update_fields)
                terminal.add_line(f"redeploy on new token: {new_dep_id[:8]}...")
                await client.close()
                return new_dep_id
            await client.close()
        except Exception as e:
            logger.error(f"Redeploy on migrated token failed: {e}")
            terminal.add_error(f"redeploy on new token failed: {str(e)}")
            return None
        return None

    async def delete_deployment(self, deployment_id: str) -> bool:
        dep = await database.get_deployment(deployment_id)
        if not dep:
            return False
        terminal = self.get_terminal(deployment_id)

        project_id = dep.get("project_id")
        railway_dep_id = dep.get("railway_deployment_id")
        primary_token = dep.get("railway_token")
        deleted_on_railway = False

        if primary_token and project_id:
            client = RailwayClient(primary_token)
            try:
                if railway_dep_id:
                    await client.delete_deployment(railway_dep_id)
                deleted_on_railway = await client.delete_project(project_id)
            except Exception as e:
                logger.error(f"Delete error on primary token: {e}")
            finally:
                await client.close()

        # Fallback: if primary token failed, try deleting project across other active tokens
        if not deleted_on_railway and project_id:
            all_tokens = await database.get_all_tokens()
            for tdoc in all_tokens:
                tok = tdoc.get("token")
                if not tok or tok == primary_token or not tdoc.get("is_active"):
                    continue
                alt_client = RailwayClient(tok)
                try:
                    if await alt_client.delete_project(project_id):
                        deleted_on_railway = True
                        break
                except Exception:
                    pass
                finally:
                    await alt_client.close()

        try:
            await database.delete_deployment(deployment_id)
            if primary_token:
                await token_manager.release_token(primary_token)

            # Clean up saved zip backup
            try:
                zip_save_path = os.path.join("data", "zips", f"{deployment_id}.zip")
                if os.path.exists(zip_save_path):
                    os.remove(zip_save_path)
            except Exception as zip_del_err:
                logger.error(f"Failed to delete zip backup: {zip_del_err}")

            terminal.add_line("deployment deleted")
            self._terminals.pop(deployment_id, None)
            return deleted_on_railway
        except Exception as e:
            logger.error(f"Delete DB cleanup error: {e}")
            return False

    async def purge_expired_token(self, token: str, reason: str = "Token expired or exhausted") -> int:
        """Delete all deployments, repo details, variables, zip backups, and the token itself."""
        deps = await database.db.deployments.find({"railway_token": token}).to_list(None)
        purged_count = 0

        for dep in deps:
            dep_id = dep.get("deployment_id")
            user_id = dep.get("user_id")
            bot_name = dep.get("dashboard_name") or dep.get("framework") or (dep_id[:8] if dep_id else "Bot")
            try:
                if dep_id:
                    await self.delete_deployment(dep_id)
                purged_count += 1
                if user_id:
                    await owner_log.send_user_notification(
                        user_id,
                        f"<b>⚠ Bot Removed ({bot_name})</b>\n\n"
                        f"<b>Reason:</b> Hosting token expired or credits exhausted.\n"
                        f"<i>All repository details, variables, and deployment data have been deleted. Please redeploy your bot.</i>",
                    )
            except Exception as e:
                logger.error(f"Failed to purge deployment {dep_id} for expired token: {e}")
                if dep_id:
                    await database.delete_deployment(dep_id)
                    self._terminals.pop(dep_id, None)
                    purged_count += 1

        # Clear any pending DEPLOY_CACHE entries referencing this token's deployments
        stale_cache_keys = [
            k for k, v in DEPLOY_CACHE.items()
            if v.get("railway_token") == token
        ]
        for k in stale_cache_keys:
            DEPLOY_CACHE.pop(k, None)

        await database.delete_token(token)
        await owner_log.send_log("token_purged", {
            "token": f"{token[:12]}...",
            "reason": reason,
            "purged_deployments": str(purged_count),
            "status": "WIPED (token, repos & variables deleted)",
        })
        return purged_count

    async def migrate_deployment(self, deployment_id: str, new_token: str = None) -> bool:
        dep = await database.get_deployment(deployment_id)
        if not dep:
            return False

        terminal = self.get_terminal(deployment_id)
        terminal.add_line("starting migration...")

        if not new_token:
            token_doc = await token_manager.get_available_token()
            if not token_doc:
                terminal.add_error("no tokens available for migration")
                return False
            new_token = token_doc["token"]
            
        try:
            from bot.services.log_service import owner_log
            await owner_log.send_user_notification(
                dep["user_id"],
                f"🔄 <b>Railway Token Switch Notification</b>\n\n"
                f"Your bot (ID: <code>{deployment_id[:8]}</code>) has been switched to a new Railway API token because the previous token was deactivated or exhausted. "
                f"The bot is now being migrated and redeployed on the new token to maintain continuous operation."
            )
        except Exception as notify_err:
            logger.error(f"Failed to send migration token switch notification: {notify_err}")

        old_token = dep["railway_token"]
        old_client = RailwayClient(old_token)
        new_client = RailwayClient(new_token)

        try:
            project_name = f"pbc-{dep['user_id']}-{int(time.time())}"
            project = await new_client.create_project(project_name)
            project_id = project["projectCreate"]["id"]

            env = await new_client.create_environment(project_id)
            env_id = env["environmentCreate"]["id"]

            is_zip = dep.get("repo_url") == "ZIP Upload"
            
            if is_zip:
                # Local ZIP migration
                zip_save_path = os.path.join("data", "zips", f"{deployment_id}.zip")
                if not os.path.exists(zip_save_path):
                    terminal.add_error("source zip file not found for migration")
                    return False
                    
                with open(zip_save_path, "rb") as f:
                    zip_data = f.read()

                service = await new_client.create_service(project_id, "bot-service")
                service_id = service["serviceCreate"]["id"]
                
                # Check if region is set or fallback
                region_code = dep.get("region", "us-west1")
                await new_client.update_service_instance_region(service_id, env_id, region_code)

                # Set variables
                if dep.get("variables"):
                    await new_client.set_environment_variables(project_id, env_id, dep["variables"], service_id=service_id)

                # Extract and deploy using Railway CLI
                extract_path = os.path.join(settings.TEMP_DIR, f"migrate_{deployment_id}")
                os.makedirs(extract_path, exist_ok=True)
                await github_client.extract_zip_to_path(zip_data, extract_path)
                
                cmd = f'railway up --detach --json --project "{project_id}" --service "{service_id}" --environment "{env_id}"'
                env_vars = os.environ.copy()
                env_vars["RAILWAY_TOKEN"] = new_token
                
                proc = await asyncio.create_subprocess_shell(
                    cmd,
                    cwd=extract_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env_vars
                )
                stdout_bytes, stderr_bytes = await proc.communicate()
                shutil.rmtree(extract_path, ignore_errors=True)
                
                if proc.returncode != 0:
                    err_msg = stderr_bytes.decode("utf-8", errors="ignore")
                    terminal.add_error(f"Railway CLI upload failed during migration: {err_msg}")
                    return False

                # Parse new deployment ID
                import re
                dep_id = None
                try:
                    stdout_str = stdout_bytes.decode("utf-8", errors="ignore")
                    import json
                    try:
                        data = json.loads(stdout_str)
                        dep_id = data.get("deploymentId") or data.get("id")
                    except Exception:
                        match = re.search(r'"(?:deployment)?Id"\s*:\s*"([^"]+)"', stdout_str)
                        if match:
                            dep_id = match.group(1)
                except Exception:
                    pass

                if not dep_id:
                    dep_id = str(uuid.uuid4())[:12]
            else:
                # GitHub migration
                parsed = github_client.parse_github_url(dep["repo_url"])
                if not parsed:
                    terminal.add_error("invalid repository URL in record")
                    return False
                    
                repo_slug = f"{parsed['owner']}/{parsed['repo']}"
                service = await new_client.create_service(project_id, "bot-service", source_repo=repo_slug)
                service_id = service["serviceCreate"]["id"]
                
                # Check if region is set or fallback
                region_code = dep.get("region", "us-west1")
                await new_client.update_service_instance_region(service_id, env_id, region_code)

                # Set variables
                if dep.get("variables"):
                    await new_client.set_environment_variables(project_id, env_id, dep["variables"], service_id=service_id)

                dep_id = await new_client.create_deployment(service_id, env_id)
                if not dep_id:
                    terminal.add_error("migration deploy failed")
                    return False

            # Generate public domain automatically
            domain_doc = await new_client.create_service_domain(service_id, env_id)
            if domain_doc and domain_doc.get("domain"):
                dep_url = f"https://{domain_doc['domain']}"
            else:
                dep_url = f"https://{project_id}.up.railway.app"

            # Wipe everything from the OLD API: project + its variables/domains.
            await self._delete_old_project(old_client, dep, deployment_id)

            await token_manager.release_token(old_token)

            await database.update_deployment(deployment_id, {
                "railway_token": new_token,
                "project_id": project_id,
                "environment_id": env_id,
                "service_id": service_id,
                "railway_deployment_id": dep_id,
                "status": "running",
                "url": dep_url,
            })

            terminal.add_line("migration completed successfully")
            return True
        except Exception as e:
            logger.error(f"Migration error: {e}")
            terminal.add_error(f"migration failed: {str(e)}")
            return False
        finally:
            await old_client.close()
            await new_client.close()

    async def _delete_old_project(self, old_client, dep: dict, deployment_id: str):
        """Delete the old Railway project (project + variables + domains) after migration."""
        old_project_id = dep.get("project_id")
        if not old_project_id:
            return
        deleted = False
        for attempt in range(2):
            try:
                deleted = await asyncio.wait_for(old_client.delete_project(old_project_id), timeout=20)
                if deleted:
                    break
            except Exception as old_err:
                logger.error(f"Failed to delete old project (attempt {attempt + 1}) for {deployment_id}: {old_err}")
                await asyncio.sleep(1)
        try:
            await self._send_log(
                "migration_cleanup",
                {
                    "deployment": deployment_id[:8],
                    "old_project": old_project_id[:12],
                    "result": "✅ Old API project & variables deleted" if deleted
                    else "⚠ Old API project could not be deleted (old token likely dead)",
                },
            )
        except Exception as log_err:
            logger.error(f"Failed to send migration cleanup log: {log_err}")

    async def switch_token(self, deployment_id: str, dead_token: str = None) -> bool:
        """Auto-switch a single deployment onto a fresh healthy Railway token.

        Picks an available token (never the dead one) and migrates the bot over.
        Returns True on success; no data is purged.
        """
        dep = await database.get_deployment(deployment_id)
        if not dep:
            return False
        dead_token = dead_token or dep.get("railway_token")
        token_doc = await token_manager.get_available_token(exclude=[dead_token] if dead_token else None)
        if not token_doc:
            logger.warning(f"No healthy Railway token available to switch deployment {deployment_id}")
            # No spare API left — tell the user their bot is safe but waiting.
            # Rate-limited so the per-minute health checker doesn't spam them.
            now = time.time()
            if now - self._no_token_notified.get(deployment_id, 0) >= self.NO_TOKEN_NOTIFY_COOLDOWN:
                self._no_token_notified[deployment_id] = now
                try:
                    await owner_log.send_user_notification(
                        dep.get("user_id"),
                        "⚠️ <b>Hosting API Unavailable</b>\n\n"
                        f"Your bot (ID: <code>{deployment_id[:8]}</code>) could not be switched automatically "
                        "because no spare Railway hosting API is currently available.\n\n"
                        "Your data is safe. The system will keep retrying automatically. "
                        "If this persists, please contact support.",
                    )
                except Exception as notify_err:
                    logger.error(f"Failed to send no-token notification: {notify_err}")
            return False
        ok = await self.migrate_deployment(deployment_id, token_doc["token"])
        if not ok:
            await token_manager.release_token(token_doc["token"])
        return ok

    async def migrate_deployments_for_token(self, dead_token: str, reason: str = "") -> dict:
        """Auto-switch every deployment off a dead token onto healthy tokens.

        Used by the automated health/rotation/cleanup workers so that a Railway
        account going down no longer takes user bots offline.
        """
        deps = await database.db.deployments.find(
            {
                "railway_token": dead_token,
                "status": {"$in": ["running", "deploying", "starting"]},
            }
        ).to_list(None)

        migrated, failed = [], []
        for dep in deps:
            dep_id = dep.get("deployment_id")
            if await self.switch_token(dep_id, dead_token=dead_token):
                migrated.append(dep_id)
            else:
                failed.append(dep_id)

        if migrated:
            await self._send_log(
                "token_switched",
                {
                    "token": f"{dead_token[:12]}...",
                    "reason": reason or "Hosting token dead",
                    "switched": str(len(migrated)),
                    "deployments": ", ".join(d[:8] for d in migrated),
                },
            )
        if failed:
            await self._send_log(
                "token_switch_failed",
                {
                    "token": f"{dead_token[:12]}...",
                    "reason": reason or "Hosting token dead",
                    "failed": ", ".join(d[:8] for d in failed),
                    "note": "No healthy token available or migration failed — add more Railway tokens!",
                },
            )
        return {"total": len(deps), "migrated": migrated, "failed": failed}

    async def get_deployment_logs(self, deployment_id: str) -> str:
        return await self.get_runtime_logs(deployment_id)

    def _format_railway_logs(self, logs: list, fallback_terminal: Optional[TerminalBuffer] = None, empty_msg: str = "No logs available yet.") -> str:
        if not logs:
            if fallback_terminal and fallback_terminal.lines:
                return fallback_terminal.get_recent(50)
            return empty_msg
        lines = []
        for entry in logs:
            raw_ts = str(entry.get("timestamp") or "")
            ts = raw_ts[11:19] if "T" in raw_ts and len(raw_ts) >= 19 else raw_ts[:8]
            sev = str(entry.get("severity") or "").lower()
            icon = "✖" if sev in ("error", "err", "fatal", "critical") else ("⚠" if sev in ("warn", "warning") else "▸")
            msg = str(entry.get("message") or "").rstrip()
            if ts:
                lines.append(f"[{ts}] {icon} {msg}")
            else:
                lines.append(f"{icon} {msg}")
        return "\n".join(lines) if lines else empty_msg

    async def _resolve_railway_dep_id(self, dep: dict, client: RailwayClient) -> Optional[str]:
        rdep_id = dep.get("railway_deployment_id")
        if isinstance(rdep_id, str) and len(rdep_id) > 10:
            return rdep_id
        if dep.get("service_id"):
            resolved = await client.get_latest_deployment_id(dep["service_id"], retries=1, delay=0.1)
            if resolved:
                await database.update_deployment(dep["deployment_id"], {"railway_deployment_id": resolved})
                return resolved
        return None

    async def get_build_logs(self, deployment_id: str, limit: int = 100) -> str:
        dep = await database.get_deployment(deployment_id)
        if not dep:
            return "Deployment not found"
        client = RailwayClient(dep["railway_token"])
        try:
            rdep_id = await self._resolve_railway_dep_id(dep, client)
            if not rdep_id:
                terminal = self._terminals.get(deployment_id)
                return terminal.get_recent(50) if (terminal and terminal.lines) else "No build logs available yet."
            logs = await client.get_build_logs(rdep_id, limit)
            terminal = self._terminals.get(deployment_id)
            return self._format_railway_logs(logs, fallback_terminal=terminal, empty_msg="No build logs available yet.")
        except Exception as e:
            return f"Error fetching build logs: {str(e)}"
        finally:
            await client.close()

    async def get_runtime_logs(self, deployment_id: str, limit: int = 100) -> str:
        dep = await database.get_deployment(deployment_id)
        if not dep:
            return "Deployment not found"
        client = RailwayClient(dep["railway_token"])
        try:
            rdep_id = await self._resolve_railway_dep_id(dep, client)
            if not rdep_id:
                return "No application logs available yet."
            logs = await client.get_runtime_logs(rdep_id, limit)
            return self._format_railway_logs(logs, empty_msg="No application logs available yet.")
        except Exception as e:
            return f"Error fetching runtime logs: {str(e)}"
        finally:
            await client.close()

    async def _send_log(self, log_type: str, data: dict):
        try:
            await database.add_log(log_type, data)
            await owner_log.send_log(log_type, **data)
        except Exception as e:
            logger.error(f"Log error: {e}")

    async def get_runtime_stats(self, deployment_id: str) -> dict:
        dep = await database.get_deployment(deployment_id)
        if not dep:
            return {}
        runtime = time.time() - dep.get("created_at", time.time())
        return {
            "status": dep.get("status", "unknown"),
            "uptime": runtime,
            "url": dep.get("url", ""),
            "restart_count": dep.get("restart_count", 0),
            "framework": dep.get("framework", "Unknown"),
            "startup_file": dep.get("startup_file", "Unknown"),
        }


deployment_engine = DeploymentEngine()

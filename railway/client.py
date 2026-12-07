import asyncio
import json
import logging
import time
from typing import Optional

import aiohttp
from bot.config.settings import settings

logger = logging.getLogger(__name__)


class RailwayClient:
    API_BASE = settings.RAILWAY_API_BASE

    def __init__(self, token: str, is_project_token: bool = False):
        self.token = (token or "").strip()
        self.is_project_token = is_project_token
        self.session: Optional[aiohttp.ClientSession] = None
        self.headers = self._build_headers()

    def _build_headers(self) -> dict:
        auth_header = (
            {"Project-Access-Token": self.token}
            if self.is_project_token
            else {"Authorization": f"Bearer {self.token}"}
        )
        return {
            **auth_header,
            "Content-Type": "application/json",
            "User-Agent": "PythonBotCloud/7.0",
        }

    async def _set_auth_mode(self, is_project_token: bool):
        if self.is_project_token == is_project_token:
            return
        self.is_project_token = is_project_token
        self.headers = self._build_headers()
        if self.session and not self.session.closed:
            await self.session.close()
        self.session = None

    async def ensure_session(self):
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(headers=self.headers)

    async def close(self):
        if self.session and not self.session.closed:
            await self.session.close()

    async def _query(self, query: str, variables: dict = None) -> dict:
        await self.ensure_session()
        payload = {"query": query}
        if variables:
            payload["variables"] = variables
        try:
            async with self.session.post(self.API_BASE, json=payload) as resp:
                if resp.status == 401:
                    raise PermissionError("Invalid Railway token")
                if resp.status != 200:
                    text = await resp.text()
                    raise Exception(f"Railway API returned HTTP {resp.status}: {text}")
                try:
                    data = await resp.json()
                except Exception as json_err:
                    text = await resp.text()
                    raise Exception(f"Failed to parse Railway API JSON (HTTP {resp.status}): {text}") from json_err
                
                if "errors" in data:
                    raise Exception(f"GraphQL error: {data['errors']}")
                return data.get("data") or {}
        except aiohttp.ClientError as e:
            logger.error(f"Railway API request failed: {e}")
            raise

    async def validate_token(self) -> bool:
        me_query = """
        query {
            me {
                id
                email
            }
        }
        """
        try:
            result = await self._query(me_query)
            if (result.get("me") or {}).get("id"):
                return True
        except Exception:
            pass

        # Fallback for Workspace-scoped tokens where `me` may not be authorized
        projects_query = """
        query {
            projects(first: 1) {
                edges {
                    node {
                        id
                    }
                }
            }
        }
        """
        try:
            result = await self._query(projects_query)
            if "projects" in result:
                return True
        except Exception:
            pass

        # Fallback for Project-scoped tokens using Project-Access-Token header
        try:
            await self._set_auth_mode(True)
            pt_query = """
            query {
                projectToken {
                    projectId
                    environmentId
                }
            }
            """
            result = await self._query(pt_query)
            if (result.get("projectToken") or {}).get("projectId"):
                return True
        except Exception:
            await self._set_auth_mode(False)
        return False

    async def get_account_info(self) -> dict:
        query = """
        query {
            me {
                id
                email
                name
                workspaces {
                    id
                    name
                    customer {
                        creditBalance
                        remainingUsageCreditBalance
                        currentUsage
                    }
                }
            }
        }
        """
        return await self._query(query)

    async def create_project(self, name: str) -> Optional[dict]:
        workspace_query = """
        query {
            me {
                workspaces {
                    id
                }
            }
        }
        """
        try:
            me_data = await self._query(workspace_query)
            workspaces = me_data.get("me", {}).get("workspaces", [])
            if not workspaces:
                logger.error("No workspaces found for user")
                return None
            workspace_id = workspaces[0]["id"]
            
            query = """
            mutation CreateProject($input: ProjectCreateInput!) {
                projectCreate(input: $input) {
                    id
                    name
                }
            }
            """
            variables = {"input": {"name": name, "workspaceId": workspace_id}}
            return await self._query(query, variables)
        except Exception as e:
            logger.error(f"Failed to create project: {e}")
            raise

    async def create_environment(self, project_id: str, name: str = "production") -> Optional[dict]:
        fetch_query = """
        query FetchProject($id: String!) {
            project(id: $id) {
                environments {
                    edges {
                        node {
                            id
                            name
                        }
                    }
                }
            }
        }
        """
        try:
            res = await self._query(fetch_query, {"id": project_id})
            envs = res.get("project", {}).get("environments", {}).get("edges", [])
            for edge in envs:
                if edge["node"]["name"] == name:
                    return {"environmentCreate": {"id": edge["node"]["id"], "name": name}}
            if envs:
                return {"environmentCreate": {"id": envs[0]["node"]["id"], "name": envs[0]["node"]["name"]}}
        except Exception as e:
            logger.error(f"Failed to fetch existing environment: {e}")

        query = """
        mutation CreateEnvironment($input: EnvironmentCreateInput!) {
            environmentCreate(input: $input) {
                id
                name
            }
        }
        """
        variables = {"input": {"projectId": project_id, "name": name}}
        try:
            return await self._query(query, variables)
        except Exception as e:
            logger.error(f"Failed to create environment: {e}")
            return None

    async def create_service(self, project_id: str, name: str, source_repo: str = None) -> Optional[dict]:
        query = """
        mutation CreateService($input: ServiceCreateInput!) {
            serviceCreate(input: $input) {
                id
                name
            }
        }
        """
        input_data = {"projectId": project_id, "name": name}
        if source_repo:
            input_data["source"] = {"repo": source_repo}
        variables = {"input": input_data}
        try:
            return await self._query(query, variables)
        except Exception as e:
            logger.error(f"Failed to create service: {e}")
            return None

    async def get_latest_deployment_id(self, service_id: str, retries: int = 4, delay: float = 1.5) -> Optional[str]:
        query = """
        query GetLatestServiceDeployment($serviceId: String!) {
            service(id: $serviceId) {
                deployments(last: 1) {
                    edges {
                        node {
                            id
                        }
                    }
                }
            }
        }
        """
        for _ in range(retries):
            try:
                res = await self._query(query, {"serviceId": service_id})
                edges = ((res.get("service") or {}).get("deployments") or {}).get("edges") or []
                if edges:
                    dep_id = (edges[-1].get("node") or {}).get("id")
                    if isinstance(dep_id, str) and dep_id:
                        return dep_id
            except Exception as e:
                logger.warning(f"Failed to resolve latest deployment ID for service {service_id}: {e}")
            await asyncio.sleep(delay)
        return None

    async def create_deployment(self, service_id: str, environment_id: str, commit_sha: Optional[str] = None) -> Optional[str]:
        if commit_sha:
            query_v2 = """
            mutation CreateDeploymentWithCommit($serviceId: String!, $environmentId: String!, $commitSha: String!) {
                serviceInstanceDeployV2(serviceId: $serviceId, environmentId: $environmentId, commitSha: $commitSha)
            }
            """
            variables_v2 = {"serviceId": service_id, "environmentId": environment_id, "commitSha": commit_sha}
            try:
                res = await self._query(query_v2, variables_v2)
                dep_id = res.get("serviceInstanceDeployV2")
                if isinstance(dep_id, str) and dep_id:
                    return dep_id
                if dep_id is True:
                    resolved = await self.get_latest_deployment_id(service_id)
                    if resolved:
                        return resolved
            except Exception as e:
                logger.warning(f"Deployment mutation 'serviceInstanceDeployV2' with commitSha failed: {str(e)[:120]}")

            query_v1 = """
            mutation CreateDeploymentV1WithCommit($serviceId: String!, $environmentId: String!, $commitSha: String!) {
                serviceInstanceDeploy(serviceId: $serviceId, environmentId: $environmentId, commitSha: $commitSha, latestCommit: true)
            }
            """
            try:
                res = await self._query(query_v1, variables_v2)
                dep_id = res.get("serviceInstanceDeploy")
                if isinstance(dep_id, str) and dep_id:
                    return dep_id
                if dep_id is True:
                    resolved = await self.get_latest_deployment_id(service_id)
                    if resolved:
                        return resolved
            except Exception as e:
                logger.warning(f"Deployment mutation 'serviceInstanceDeploy' with commitSha+latestCommit failed: {str(e)[:120]}")

        # Fallback without explicit commitSha: prefer serviceInstanceDeployV2 first (returns UUID string),
        # then serviceInstanceDeploy(latestCommit: true) with UUID resolution.
        try:
            query_v2_plain = """
            mutation CreateDeploymentV2($serviceId: String!, $environmentId: String!) {
                serviceInstanceDeployV2(serviceId: $serviceId, environmentId: $environmentId)
            }
            """
            res = await self._query(query_v2_plain, {"serviceId": service_id, "environmentId": environment_id})
            dep_id = res.get("serviceInstanceDeployV2")
            if isinstance(dep_id, str) and dep_id:
                return dep_id
        except Exception as e:
            logger.warning(f"Deployment mutation 'serviceInstanceDeployV2' failed: {str(e)[:120]}")

        for query_str, field_name in (
            (
                "mutation CreateDeploymentLatest($serviceId: String!, $environmentId: String!) { serviceInstanceDeploy(serviceId: $serviceId, environmentId: $environmentId, latestCommit: true) }",
                "serviceInstanceDeploy",
            ),
            (
                "mutation CreateDeployment($serviceId: String!, $environmentId: String!) { serviceInstanceDeploy(serviceId: $serviceId, environmentId: $environmentId) }",
                "serviceInstanceDeploy",
            ),
        ):
            try:
                res = await self._query(query_str, {"serviceId": service_id, "environmentId": environment_id})
                dep_id = res.get(field_name)
                if isinstance(dep_id, str) and dep_id:
                    return dep_id
                if dep_id is True:
                    resolved = await self.get_latest_deployment_id(service_id)
                    if resolved:
                        return resolved
            except Exception as e:
                logger.warning(f"Deployment mutation '{field_name}' failed: {str(e)[:80]}")
                continue
        logger.error("All deployment mutations failed")
        return None

    async def trigger_deploy(self, service_id: str, environment_id: str) -> bool:
        query = """
        mutation Deploy($serviceId: String!, $environmentId: String!) {
            serviceInstanceRedeploy(serviceId: $serviceId, environmentId: $environmentId)
        }
        """
        variables = {"serviceId": service_id, "environmentId": environment_id}
        try:
            res = await self._query(query, variables)
            return bool(res.get("serviceInstanceRedeploy"))
        except Exception as e:
            logger.error(f"Failed to trigger deploy: {e}")
            return False

    async def get_deployment(self, deployment_id: str) -> Optional[dict]:
        query = """
        query GetDeployment($id: String!) {
            deployment(id: $id) {
                id
                status
                url
                createdAt
                staticUrl
                canRedeploy
                meta
            }
        }
        """
        variables = {"id": deployment_id}
        try:
            return await self._query(query, variables)
        except Exception as e:
            logger.error(f"Failed to get deployment: {e}")
            return None

    async def get_deployment_logs(self, deployment_id: str) -> list:
        return await self.get_runtime_logs(deployment_id)

    async def get_build_logs(self, deployment_id: str, limit: int = 100) -> list:
        query = """
        query GetBuildLogs($deploymentId: String!, $limit: Int) {
            buildLogs(deploymentId: $deploymentId, limit: $limit) {
                timestamp
                message
                severity
            }
        }
        """
        variables = {"deploymentId": deployment_id, "limit": limit}
        try:
            result = await self._query(query, variables)
            return result.get("buildLogs", [])
        except Exception as e:
            logger.error(f"Failed to get build logs: {e}")
            return []

    async def get_runtime_logs(self, deployment_id: str, limit: int = 100) -> list:
        query = """
        query GetRuntimeLogs($deploymentId: String!, $limit: Int) {
            deploymentLogs(deploymentId: $deploymentId, limit: $limit) {
                timestamp
                message
                severity
            }
        }
        """
        variables = {"deploymentId": deployment_id, "limit": limit}
        try:
            result = await self._query(query, variables)
            return result.get("deploymentLogs", [])
        except Exception as e:
            logger.error(f"Failed to get runtime logs: {e}")
            return []

    async def get_regions(self) -> list:
        query = """
        query {
            regions {
                name
                country
                location
            }
        }
        """
        try:
            result = await self._query(query)
            return result.get("regions", [])
        except Exception as e:
            logger.error(f"Failed to get regions: {e}")
            return []

    async def update_service_instance_region(self, service_id: str, environment_id: str, region: str) -> bool:
        query = """
        mutation UpdateServiceInstance($serviceId: String!, $environmentId: String!, $input: ServiceInstanceUpdateInput!) {
            serviceInstanceUpdate(serviceId: $serviceId, environmentId: $environmentId, input: $input)
        }
        """
        variables = {
            "serviceId": service_id,
            "environmentId": environment_id,
            "input": {
                "region": region
            }
        }
        try:
            result = await self._query(query, variables)
            return bool(result.get("serviceInstanceUpdate"))
        except Exception as e:
            logger.error(f"Failed to update service instance region: {e}")
            return False

    async def create_service_domain(self, service_id: str, environment_id: str) -> Optional[dict]:
        query = """
        mutation CreateServiceDomain($input: ServiceDomainCreateInput!) {
            serviceDomainCreate(input: $input) {
                id
                domain
            }
        }
        """
        variables = {
            "input": {
                "serviceId": service_id,
                "environmentId": environment_id
            }
        }
        try:
            result = await self._query(query, variables)
            return result.get("serviceDomainCreate")
        except Exception as e:
            logger.error(f"Failed to create service domain: {e}")
            return None

    async def create_custom_domain(self, project_id: str, environment_id: str, service_id: str, domain: str) -> Optional[dict]:
        query = """
        mutation CreateCustomDomain($input: CustomDomainCreateInput!) {
            customDomainCreate(input: $input) {
                id
                domain
            }
        }
        """
        variables = {
            "input": {
                "projectId": project_id,
                "environmentId": environment_id,
                "serviceId": service_id,
                "domain": domain
            }
        }
        try:
            result = await self._query(query, variables)
            return result.get("customDomainCreate")
        except Exception as e:
            logger.error(f"Failed to create custom domain: {e}")
            return None

    async def get_service_domains(self, project_id: str, environment_id: str, service_id: str) -> dict:
        query = """
        query GetDomains($projectId: String!, $environmentId: String!, $serviceId: String!) {
            domains(projectId: $projectId, environmentId: $environmentId, serviceId: $serviceId) {
                serviceDomains {
                    id
                    domain
                }
                customDomains {
                    id
                    domain
                }
            }
        }
        """
        variables = {
            "projectId": project_id,
            "environmentId": environment_id,
            "serviceId": service_id
        }
        try:
            result = await self._query(query, variables)
            return result.get("domains", {})
        except Exception as e:
            logger.error(f"Failed to get service domains: {e}")
            return {}

    async def delete_service_domain(self, domain_id: str) -> bool:
        query = """
        mutation DeleteServiceDomain($id: String!) {
            serviceDomainDelete(id: $id)
        }
        """
        variables = {"id": domain_id}
        try:
            result = await self._query(query, variables)
            return bool(result.get("serviceDomainDelete"))
        except Exception as e:
            logger.error(f"Failed to delete service domain: {e}")
            return False

    async def delete_deployment(self, deployment_id: str) -> bool:
        for field in ("deploymentRemove", "deploymentStop"):
            query = f"""
            mutation StopOrRemoveDeployment($id: String!) {{
                {field}(id: $id)
            }}
            """
            variables = {"id": deployment_id}
            try:
                res = await self._query(query, variables)
                if res.get(field):
                    return True
            except Exception as e:
                logger.warning(f"Deployment mutation '{field}' failed for {deployment_id}: {e}")
        return False

    async def get_environment_variables(self, project_id: str, environment_id: str) -> list:
        query = """
        query GetVariables($projectId: String!, $environmentId: String!) {
            environment(projectId: $projectId, id: $environmentId) {
                variables {
                    ... on Variable {
                        id
                        name
                        value
                    }
                }
            }
        }
        """
        variables = {"projectId": project_id, "environmentId": environment_id}
        try:
            result = await self._query(query, variables)
            return result.get("environment", {}).get("variables", [])
        except Exception:
            return []

    async def set_environment_variable(self, project_id: str, environment_id: str, name: str, value: str, service_id: str = None) -> bool:
        query = """
        mutation SetVariable($input: VariableUpsertInput!) {
            variableUpsert(input: $input)
        }
        """
        input_data = {
            "projectId": project_id,
            "environmentId": environment_id,
            "name": name,
            "value": value
        }
        if service_id:
            input_data["serviceId"] = service_id
        variables = {"input": input_data}
        try:
            res = await self._query(query, variables)
            return bool(res.get("variableUpsert"))
        except Exception as e:
            logger.error(f"Failed to set variable: {e}")
            return False

    async def set_environment_variables(self, project_id: str, environment_id: str, variables: dict, service_id: str = None) -> bool:
        query = """
        mutation VariableCollectionUpsert($input: VariableCollectionUpsertInput!) {
            variableCollectionUpsert(input: $input)
        }
        """
        input_data = {
            "projectId": project_id,
            "environmentId": environment_id,
            "variables": variables
        }
        if service_id:
            input_data["serviceId"] = service_id
        payload_vars = {"input": input_data}
        try:
            res = await self._query(query, payload_vars)
            return bool(res.get("variableCollectionUpsert"))
        except Exception as e:
            logger.error(f"Failed to set bulk variables: {e}")
            return False


    async def delete_environment_variable(self, project_id: str, environment_id: str, name: str, service_id: str = None) -> bool:
        query = """
        mutation DeleteVariable($input: VariableDeleteInput!) {
            variableDelete(input: $input)
        }
        """
        input_data = {
            "projectId": project_id,
            "environmentId": environment_id,
            "name": name
        }
        if service_id:
            input_data["serviceId"] = service_id
        variables = {"input": input_data}
        try:
            res = await self._query(query, variables)
            return bool(res.get("variableDelete"))
        except Exception as e:
            logger.error(f"Failed to delete variable: {e}")
            return False

    async def get_project_usage(self, project_id: str) -> dict:
        query = """
        query GetUsage($projectId: String!) {
            project(id: $projectId) {
                usage {
                    cpu
                    memory
                    network
                }
            }
        }
        """
        variables = {"projectId": project_id}
        try:
            return await self._query(query, variables)
        except Exception:
            return {}

    async def delete_project(self, project_id: str) -> bool:
        query = """
        mutation DeleteProject($id: String!) {
            projectDelete(id: $id)
        }
        """
        variables = {"id": project_id}
        try:
            res = await self._query(query, variables)
            return bool(res.get("projectDelete", False))
        except Exception as e:
            logger.error(f"Failed to delete project: {e}")
            return False

    async def list_all_projects(self) -> list:
        """List all projects under this token's account or workspace."""
        query = """
        query {
            me {
                workspaces {
                    projects {
                        edges {
                            node {
                                id
                                name
                                createdAt
                            }
                        }
                    }
                }
            }
        }
        """
        try:
            result = await self._query(query)
            projects = []
            workspaces = (result.get("me") or {}).get("workspaces", [])
            for ws in workspaces:
                for edge in ws.get("projects", {}).get("edges", []):
                    node = edge.get("node", {})
                    if node.get("id"):
                        projects.append(node)
            if projects:
                return projects
        except Exception as e:
            logger.debug(f"me.workspaces projects query failed, trying direct projects query: {e}")

        fallback_query = """
        query {
            projects {
                edges {
                    node {
                        id
                        name
                        createdAt
                    }
                }
            }
        }
        """
        try:
            result = await self._query(fallback_query)
            projects = []
            for edge in (result.get("projects") or {}).get("edges", []):
                node = edge.get("node", {})
                if node.get("id"):
                    projects.append(node)
            return projects
        except Exception as e:
            logger.error(f"Failed to list all projects: {e}")
            return []

    async def get_project_services_status(self, project_id: str) -> list:
        """Get all services and their latest deployment status for a project."""
        query = """
        query GetProjectServices($id: String!) {
            project(id: $id) {
                services {
                    edges {
                        node {
                            id
                            name
                            deployments(last: 1) {
                                edges {
                                    node {
                                        id
                                        status
                                        createdAt
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        """
        variables = {"id": project_id}
        try:
            result = await self._query(query, variables)
            services = []
            for edge in result.get("project", {}).get("services", {}).get("edges", []):
                node = edge.get("node", {})
                dep_edges = node.get("deployments", {}).get("edges", [])
                latest_status = None
                latest_dep_id = None
                if dep_edges:
                    latest = dep_edges[-1].get("node", {})
                    latest_status = latest.get("status")
                    latest_dep_id = latest.get("id")
                services.append({
                    "service_id": node.get("id"),
                    "service_name": node.get("name"),
                    "latest_status": latest_status,
                    "latest_dep_id": latest_dep_id,
                })
            return services
        except Exception as e:
            logger.error(f"Failed to get project services status for {project_id}: {e}")
            return []

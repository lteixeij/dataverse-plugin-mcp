"""MCP server to help develop and register Microsoft Dataverse (Power Platform) plug-ins.

Combines two tools that are already authenticated on the machine:
- pac CLI: project scaffolding, build, and push of already-registered packages.
- az CLI (same account/tenant as pac): access token for read/write calls to the
  Dataverse Web API (listing and registering SDK message processing steps).

The first-time registration of a plug-in package (getting the pluginId) still
requires the Plugin Registration Tool -- there is no CLI command for that. After
that initial step, everything here is scriptable.
"""

import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

import httpx
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("dataverse-plugins")

PLUGINS_DIR = Path(__file__).parent / "plugins"
API_VERSION = "v9.2"

STAGE_LABELS = {10: "PreValidation", 20: "PreOperation", 40: "PostOperation"}
STAGE_BY_NAME = {v.lower(): k for k, v in STAGE_LABELS.items()}
MODE_LABELS = {0: "Synchronous", 1: "Asynchronous"}
IMAGE_TYPE_LABELS = {0: "PreImage", 1: "PostImage", 2: "Both"}
IMAGE_TYPE_BY_NAME = {v.lower(): k for k, v in IMAGE_TYPE_LABELS.items()}
SOURCE_TYPE_LABELS = {0: "Database", 1: "Disk", 2: "Normal", 3: "AzureWebApp", 4: "File Store"}
ISOLATION_MODE_LABELS = {1: "None", 2: "Sandbox", 3: "External"}

_GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

_EXE_CACHE: dict[str, str] = {}


class CommandError(RuntimeError):
    pass


def _resolve(name: str) -> str:
    if name not in _EXE_CACHE:
        path = shutil.which(name)
        if not path:
            raise CommandError(f"'{name}' not found on PATH.")
        _EXE_CACHE[name] = path
    return _EXE_CACHE[name]


def _run(cmd: list[str], cwd: Optional[Path] = None) -> str:
    cmd = [_resolve(cmd[0]), *cmd[1:]]
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, shell=False)
    if result.returncode != 0:
        raise CommandError(f"Command failed: {' '.join(cmd)}\n{result.stdout}\n{result.stderr}")
    return result.stdout


def _is_guid(value: str) -> bool:
    return bool(_GUID_RE.match(value))


def _parse_auth_list(output: str) -> list[dict]:
    profiles = []
    for line in output.splitlines():
        line = line.rstrip()
        m = re.match(r"^\[(\d+)\]\s*(\*)?\s*(.*)$", line)
        if not m:
            continue
        index, active, rest = m.group(1), bool(m.group(2)), m.group(3)
        url_match = re.search(r"(https?://\S+)\s*$", rest)
        if not url_match:
            continue
        url = url_match.group(1).rstrip("/")
        before = rest[: url_match.start()].strip()
        email_match = re.search(r"[\w.+-]+@[\w.-]+", before)
        email = email_match.group(0) if email_match else ""
        tokens = before.split()
        environment = tokens[-1] if tokens else ""
        profiles.append(
            {
                "index": int(index),
                "active": active,
                "user": email,
                "environment": environment,
                "url": url,
            }
        )
    return profiles


def _active_environment_url() -> str:
    profiles = _parse_auth_list(_run(["pac", "auth", "list"]))
    for p in profiles:
        if p["active"]:
            return p["url"]
    raise CommandError(
        "No active authentication profile in the pac CLI. Run 'pac auth create' "
        "or pick an existing one with select_environment()."
    )


def _resolve_environment(environment: str) -> str:
    if not environment:
        return _active_environment_url()
    if environment.startswith("http"):
        return environment.rstrip("/")
    profiles = _parse_auth_list(_run(["pac", "auth", "list"]))
    for p in profiles:
        if str(p["index"]) == environment or p["environment"].lower() == environment.lower():
            return p["url"]
    raise CommandError(f"Environment '{environment}' not found. Use list_environments() to see the options.")


def _token(env_url: str) -> str:
    token = _run(["az", "account", "get-access-token", "--resource", env_url, "--query", "accessToken", "-o", "tsv"]).strip()
    if not token:
        raise CommandError("Could not obtain a token via 'az account get-access-token'. Run 'az login' first.")
    return token


def _headers(env_url: str) -> dict:
    return {
        "Authorization": f"Bearer {_token(env_url)}",
        "OData-MaxVersion": "4.0",
        "OData-Version": "4.0",
        "Accept": "application/json",
        "Content-Type": "application/json; charset=utf-8",
    }


def _web_api_get(env_url: str, path: str, params: Optional[dict] = None) -> dict:
    resp = httpx.get(f"{env_url}/api/data/{API_VERSION}/{path}", headers=_headers(env_url), params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def _web_api_post(env_url: str, path: str, body: dict) -> httpx.Response:
    resp = httpx.post(f"{env_url}/api/data/{API_VERSION}/{path}", headers=_headers(env_url), json=body, timeout=30)
    resp.raise_for_status()
    return resp


def _web_api_patch(env_url: str, path: str, body: dict) -> httpx.Response:
    resp = httpx.patch(f"{env_url}/api/data/{API_VERSION}/{path}", headers=_headers(env_url), json=body, timeout=30)
    resp.raise_for_status()
    return resp


def _web_api_delete(env_url: str, path: str) -> None:
    resp = httpx.delete(f"{env_url}/api/data/{API_VERSION}/{path}", headers=_headers(env_url), timeout=30)
    resp.raise_for_status()


def _organization_id(env_url: str) -> str:
    return _web_api_get(env_url, "WhoAmI")["OrganizationId"]


def _resolve_plugin_type(env_url: str, name_or_id: str) -> str:
    if _is_guid(name_or_id):
        return name_or_id
    matches = _web_api_get(
        env_url,
        "plugintypes",
        {
            "$select": "plugintypeid,typename,friendlyname",
            "$filter": f"typename eq '{name_or_id}' or friendlyname eq '{name_or_id}'",
        },
    ).get("value", [])
    if not matches:
        raise CommandError(f"Plugin class '{name_or_id}' not found. Use list_plugin_types() first.")
    return matches[0]["plugintypeid"]


# --- tools: environment -------------------------------------------------------


@mcp.tool()
def list_environments() -> list[dict]:
    """List the authentication profiles (Dataverse environments) configured in the pac CLI."""
    return _parse_auth_list(_run(["pac", "auth", "list"]))


@mcp.tool()
def select_environment(index: int) -> str:
    """Set which authentication profile/Dataverse environment is active (index from list_environments)."""
    _run(["pac", "auth", "select", "--index", str(index)])
    return f"Active environment now: {_active_environment_url()}"


# --- tools: local development --------------------------------------------------


_CSHARP_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@mcp.tool()
def create_plugin_project(name: str, author: str = "", sign: bool = True) -> str:
    """Create a new C# Dataverse plug-in project (pac plugin init) under plugins/<name>.

    Generates a .NET (net462) project with a sample Plugin1 class ready to edit.
    Does not register anything in Dataverse -- it only creates the code locally.

    name: must be a valid C# identifier (no hyphens/spaces) -- it becomes the project namespace.
    sign: defaults to True -- generates a .snk key and signs the assembly with a strong name
      (required by classic assembly registration). Use False (--skip-signing) only if the
      package bundles unsigned third-party dependent assemblies.
    """
    if not _CSHARP_IDENTIFIER_RE.match(name):
        raise CommandError(
            f"Invalid name: '{name}'. Use a valid C# identifier (letters, digits, underscore, "
            "no hyphens/spaces) -- the name becomes the project namespace."
        )
    destination = PLUGINS_DIR / name
    if destination.exists():
        raise CommandError(f"A project already exists at {destination}")
    PLUGINS_DIR.mkdir(exist_ok=True)
    cmd = ["pac", "plugin", "init", "-o", str(destination)]
    if not sign:
        cmd.append("--skip-signing")
    if author:
        cmd += ["-a", author]
    _run(cmd)
    signing_note = "signed with a strong name (.snk key generated in the project)" if sign else "unsigned (--skip-signing)"
    return (
        f"Project created at {destination} ({signing_note})\n"
        "Edit the logic in Plugin1.cs, then use build_plugin() to build it."
    )


@mcp.tool()
def build_plugin(project_path: str, configuration: str = "Debug") -> str:
    """Build the plug-in project with 'dotnet build' and return the build output."""
    path = Path(project_path)
    if not path.exists():
        raise CommandError(f"Path not found: {path}")
    return _run(["dotnet", "build", "-c", configuration], cwd=path)


@mcp.tool()
def open_registration_tool() -> str:
    """Open the Plugin Registration Tool (PRT) for the FIRST registration of a plug-in package.

    'pac plugin push' only UPDATES a package that already exists in Dataverse (it needs the
    pluginId). The first-time registration of a new package still requires the PRT or the
    Visual Studio extension -- there is no CLI command to create the package from scratch.
    After registering it for the first time in the PRT, copy the package/assembly GUID shown
    there and use it in push_plugin_update() for every following update.
    """
    kwargs = {}
    if hasattr(subprocess, "DETACHED_PROCESS"):
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS
    subprocess.Popen([_resolve("pac"), "tool", "prt"], **kwargs)
    return "Opening the Plugin Registration Tool in a separate window..."


@mcp.tool()
def push_plugin_update(
    project_path: str,
    plugin_id: str,
    environment: str = "",
    configuration: str = "Debug",
    item_type: str = "Nuget",
    file_path: str = "",
) -> str:
    """Rebuild and push (upload) a plug-in that is ALREADY REGISTERED in Dataverse.

    plugin_id: GUID of the PluginPackage (or PluginAssembly), obtained from the first
      registration via the PRT.
    environment: index, name, or URL from list_environments(); empty uses the pac active environment.
    item_type: 'Nuget' (package generated by pac plugin init, plugin_id = PluginPackage) or
      'Assembly' (loose dll, plugin_id = PluginAssembly -- requires file_path pointing to the
      compiled .dll, e.g. bin/Debug/net462/ProjectName.dll).
    file_path: relative to project_path; required when item_type='Assembly'.
    WARNING: this replaces the code currently running in the given environment.
    """
    path = Path(project_path)
    if not path.exists():
        raise CommandError(f"Path not found: {path}")
    if item_type.lower() == "assembly" and not file_path:
        raise CommandError("item_type='Assembly' requires file_path pointing to the compiled .dll.")
    cmd = ["pac", "plugin", "push", "--pluginId", plugin_id, "-c", configuration, "-t", item_type]
    if file_path:
        cmd += ["--pluginFile", file_path]
    if environment:
        cmd += ["--environment", _resolve_environment(environment)]
    return _run(cmd, cwd=path)


# --- tools: Dataverse queries (read-only) --------------------------------------


@mcp.tool()
def list_registered_plugins(environment: str = "") -> dict:
    """List the plug-in packages (pluginpackages) and assemblies (pluginassemblies) registered in the environment."""
    env_url = _resolve_environment(environment)
    packages = _web_api_get(env_url, "pluginpackages", {"$select": "pluginpackageid,name,version"}).get("value", [])
    assemblies = _web_api_get(
        env_url, "pluginassemblies", {"$select": "pluginassemblyid,name,version,ismanaged"}
    ).get("value", [])
    return {"environment": env_url, "packages": packages, "assemblies": assemblies}


@mcp.tool()
def list_plugin_types(assembly_name_or_id: str, environment: str = "") -> list[dict]:
    """List the plug-in classes (plugintypes) of an assembly, given the assembly's name or GUID."""
    env_url = _resolve_environment(environment)
    assembly_id = assembly_name_or_id
    if not _is_guid(assembly_name_or_id):
        matches = _web_api_get(
            env_url,
            "pluginassemblies",
            {"$select": "pluginassemblyid,name", "$filter": f"name eq '{assembly_name_or_id}'"},
        ).get("value", [])
        if not matches:
            raise CommandError(f"Assembly '{assembly_name_or_id}' not found in {env_url}")
        assembly_id = matches[0]["pluginassemblyid"]
    return _web_api_get(
        env_url,
        "plugintypes",
        {"$select": "plugintypeid,typename,friendlyname", "$filter": f"_pluginassemblyid_value eq {assembly_id}"},
    ).get("value", [])


@mcp.tool()
def list_steps(plugin_type_name_or_id: str, environment: str = "") -> list[dict]:
    """List the SDK message processing steps (message/entity/stage) of a plug-in class."""
    env_url = _resolve_environment(environment)
    type_id = _resolve_plugin_type(env_url, plugin_type_name_or_id)
    steps = _web_api_get(
        env_url,
        "sdkmessageprocessingsteps",
        {
            "$select": "sdkmessageprocessingstepid,name,stage,mode,statecode,rank,filteringattributes",
            "$filter": f"_plugintypeid_value eq {type_id}",
            "$expand": "sdkmessageid($select=name),sdkmessagefilterid($select=primaryobjecttypecode)",
        },
    ).get("value", [])
    return [
        {
            "id": s["sdkmessageprocessingstepid"],
            "name": s["name"],
            "message": (s.get("sdkmessageid") or {}).get("name"),
            "entity": (s.get("sdkmessagefilterid") or {}).get("primaryobjecttypecode"),
            "stage": STAGE_LABELS.get(s["stage"], s["stage"]),
            "mode": MODE_LABELS.get(s["mode"], s["mode"]),
            "filtering_attributes": s.get("filteringattributes"),
            "enabled": s["statecode"] == 0,
        }
        for s in steps
    ]


# --- tools: step registration (write) ------------------------------------------


@mcp.tool()
def create_step(
    plugin_type_name_or_id: str,
    message: str,
    entity: str = "",
    stage: str = "PostOperation",
    asynchronous: bool = False,
    filtering_attributes: str = "",
    step_name: str = "",
    rank: int = 1,
    configuration: str = "",
    impersonate_user_id: str = "",
    environment: str = "",
) -> dict:
    """Register a new SDK message processing step, binding a plug-in class to a message/entity/stage.

    plugin_type_name_or_id: typename (Namespace.Class), friendlyname, or GUID of the plugintype
      -- use list_plugin_types() to find it.
    message: Dataverse message name, e.g. 'Create', 'Update', 'Delete'.
    entity: logical name of the table (e.g. 'account'); empty = all entities that support the message.
    stage: 'PreValidation', 'PreOperation', or 'PostOperation'.
    filtering_attributes: comma-separated list of columns (only meaningful for 'Update').
    rank: execution order among steps in the same stage/message/entity (lower runs first).
    configuration: free text (unsecure configuration) passed to the plugin's constructor.
    impersonate_user_id: GUID of a systemuser to run the step as ("Run in User's Context");
      empty = runs as the user who triggered the operation.
    WARNING: this creates a real record in the environment -- the plug-in starts executing for real.
    """
    env_url = _resolve_environment(environment)
    type_id = _resolve_plugin_type(env_url, plugin_type_name_or_id)

    stage_num = STAGE_BY_NAME.get(stage.lower())
    if stage_num is None:
        raise CommandError(f"Invalid stage: '{stage}'. Use PreValidation, PreOperation, or PostOperation.")

    msgs = _web_api_get(env_url, "sdkmessages", {"$select": "sdkmessageid,name", "$filter": f"name eq '{message}'"}).get(
        "value", []
    )
    if not msgs:
        raise CommandError(f"Message '{message}' not found in Dataverse.")
    sdkmessageid = msgs[0]["sdkmessageid"]

    filter_id = None
    if entity:
        filters = _web_api_get(
            env_url,
            "sdkmessagefilters",
            {
                "$select": "sdkmessagefilterid,primaryobjecttypecode",
                "$filter": f"primaryobjecttypecode eq '{entity}' and _sdkmessageid_value eq {sdkmessageid}",
            },
        ).get("value", [])
        if not filters:
            raise CommandError(f"There is no valid combination of message '{message}' + entity '{entity}'.")
        filter_id = filters[0]["sdkmessagefilterid"]

    body: dict = {
        "name": step_name or f"{plugin_type_name_or_id}: {message} of {entity or 'any Entity'}",
        "plugintypeid@odata.bind": f"/plugintypes({type_id})",
        "sdkmessageid@odata.bind": f"/sdkmessages({sdkmessageid})",
        "stage": stage_num,
        "mode": 1 if asynchronous else 0,
        "rank": rank,
        "supporteddeployment": 0,
    }
    if filter_id:
        body["sdkmessagefilterid@odata.bind"] = f"/sdkmessagefilters({filter_id})"
    if filtering_attributes:
        body["filteringattributes"] = filtering_attributes
    if configuration:
        body["configuration"] = configuration
    if impersonate_user_id:
        body["impersonatinguserid@odata.bind"] = f"/systemusers({impersonate_user_id})"

    resp = _web_api_post(env_url, "sdkmessageprocessingsteps", body)
    return {"created": True, "reference": resp.headers.get("OData-EntityId", "")}


@mcp.tool()
def update_step(
    step_id: str,
    name: str = "",
    stage: str = "",
    asynchronous: Optional[bool] = None,
    rank: Optional[int] = None,
    filtering_attributes: Optional[str] = None,
    configuration: Optional[str] = None,
    environment: str = "",
) -> str:
    """Update properties of an existing SDK message processing step.

    Each optional parameter is only changed if provided (None/empty = keep the current value),
    except filtering_attributes and configuration: pass an explicit empty string to clear the field.
    """
    env_url = _resolve_environment(environment)
    body: dict = {}
    if name:
        body["name"] = name
    if stage:
        stage_num = STAGE_BY_NAME.get(stage.lower())
        if stage_num is None:
            raise CommandError(f"Invalid stage: '{stage}'. Use PreValidation, PreOperation, or PostOperation.")
        body["stage"] = stage_num
    if asynchronous is not None:
        body["mode"] = 1 if asynchronous else 0
    if rank is not None:
        body["rank"] = rank
    if filtering_attributes is not None:
        body["filteringattributes"] = filtering_attributes
    if configuration is not None:
        body["configuration"] = configuration
    if not body:
        raise CommandError("No field provided to update.")
    _web_api_patch(env_url, f"sdkmessageprocessingsteps({step_id})", body)
    return f"Step {step_id} updated: {', '.join(body.keys())}."


@mcp.tool()
def delete_step(step_id: str, environment: str = "") -> str:
    """Delete an SDK message processing step (its images are removed in cascade).

    WARNING: the plug-in stops executing for this message/entity/stage combination.
    """
    env_url = _resolve_environment(environment)
    _web_api_delete(env_url, f"sdkmessageprocessingsteps({step_id})")
    return f"Step {step_id} deleted."


@mcp.tool()
def set_secure_configuration(step_id: str, value: str, environment: str = "") -> str:
    """Set the Secure Configuration of a step (text only accessible to the plug-in, not shown in the PRT/UI).

    Creates the secure configuration record if the step doesn't have one yet, or updates the existing one.
    """
    env_url = _resolve_environment(environment)
    step = _web_api_get(
        env_url,
        f"sdkmessageprocessingsteps({step_id})",
        {"$select": "_sdkmessageprocessingstepsecureconfigid_value"},
    )
    config_id = step.get("_sdkmessageprocessingstepsecureconfigid_value")
    if config_id:
        _web_api_patch(env_url, f"sdkmessageprocessingstepsecureconfigs({config_id})", {"secureconfig": value})
        return f"Secure configuration updated for step {step_id}."
    resp = _web_api_post(env_url, "sdkmessageprocessingstepsecureconfigs", {"secureconfig": value})
    reference = resp.headers.get("OData-EntityId", "")
    new_id = reference.rstrip(")").split("(")[-1]
    _web_api_patch(
        env_url,
        f"sdkmessageprocessingsteps({step_id})",
        {"sdkmessageprocessingstepsecureconfigid@odata.bind": f"/sdkmessageprocessingstepsecureconfigs({new_id})"},
    )
    return f"Secure configuration created and linked to step {step_id}."


@mcp.tool()
def toggle_step(step_id: str, enabled: bool, environment: str = "") -> str:
    """Enable or disable an existing SDK message processing step."""
    env_url = _resolve_environment(environment)
    body = {"State": 0, "Status": 1} if enabled else {"State": 1, "Status": 2}
    _web_api_post(env_url, f"sdkmessageprocessingsteps({step_id})/Microsoft.Dynamics.CRM.SetState", body)
    return f"Step {step_id} is now {'enabled' if enabled else 'disabled'}."


@mcp.tool()
def create_step_image(step_id: str, attributes: str = "", image_type: str = "PreImage", alias: str = "", environment: str = "") -> dict:
    """Register a pre/post image on an existing step, so the plug-in can read values before/after the operation.

    step_id: GUID of the step (returned by create_step or list_steps).
    attributes: comma-separated list of columns to include (e.g. 'description,firstname'); empty = all columns.
    image_type: 'PreImage' (values before the operation), 'PostImage' (after), or 'Both'.
      Pre-Image is not available for the 'Create' message (the row does not exist yet);
      Post-Image is not available for 'Delete'.
    alias: name used in the C# code to access the image
      (e.g. localPluginContext.PluginExecutionContext.PreEntityImages["PreImage"]).
      Empty uses 'image_type' itself as the alias.
    """
    env_url = _resolve_environment(environment)
    type_num = IMAGE_TYPE_BY_NAME.get(image_type.lower())
    if type_num is None:
        raise CommandError(f"Invalid image type: '{image_type}'. Use PreImage, PostImage, or Both.")
    final_alias = alias or image_type

    body: dict = {
        "name": final_alias,
        "entityalias": final_alias,
        "imagetype": type_num,
        "messagepropertyname": "Target",
        "sdkmessageprocessingstepid@odata.bind": f"/sdkmessageprocessingsteps({step_id})",
    }
    if attributes:
        body["attributes"] = attributes

    resp = _web_api_post(env_url, "sdkmessageprocessingstepimages", body)
    return {"created": True, "reference": resp.headers.get("OData-EntityId", "")}


@mcp.tool()
def list_images(step_id: str, environment: str = "") -> list[dict]:
    """List the pre/post images registered on an SDK message processing step."""
    env_url = _resolve_environment(environment)
    images = _web_api_get(
        env_url,
        "sdkmessageprocessingstepimages",
        {
            "$select": "sdkmessageprocessingstepimageid,name,entityalias,imagetype,attributes,messagepropertyname",
            "$filter": f"_sdkmessageprocessingstepid_value eq {step_id}",
        },
    ).get("value", [])
    return [
        {
            "id": img["sdkmessageprocessingstepimageid"],
            "alias": img["entityalias"],
            "type": IMAGE_TYPE_LABELS.get(img["imagetype"], img["imagetype"]),
            "attributes": img.get("attributes"),
        }
        for img in images
    ]


@mcp.tool()
def update_image(
    image_id: str,
    attributes: Optional[str] = None,
    alias: Optional[str] = None,
    image_type: Optional[str] = None,
    environment: str = "",
) -> dict:
    """"Update" the attributes, alias, or type of an already-registered pre/post image.

    The Dataverse Web API rejects direct PATCH on sdkmessageprocessingstepimages (it always
    returns the generic, undocumented 0x80040216 error -- confirmed by testing; it looks like an
    undocumented platform limitation for this table). So this tool recreates the image instead:
    it reads the current values, deletes it, and creates a new one with the merged fields, bound
    to the same step. The image 'id' changes -- use the value returned by this call.
    Leave a parameter out (None) to keep its current value.
    """
    env_url = _resolve_environment(environment)
    current = _web_api_get(
        env_url,
        f"sdkmessageprocessingstepimages({image_id})",
        {"$select": "entityalias,imagetype,attributes,messagepropertyname,_sdkmessageprocessingstepid_value"},
    )
    new_alias = alias or current["entityalias"]
    if image_type:
        new_type_num = IMAGE_TYPE_BY_NAME.get(image_type.lower())
        if new_type_num is None:
            raise CommandError(f"Invalid image type: '{image_type}'. Use PreImage, PostImage, or Both.")
    else:
        new_type_num = current["imagetype"]
    new_attributes = attributes if attributes is not None else (current.get("attributes") or "")
    step_id = current["_sdkmessageprocessingstepid_value"]

    _web_api_delete(env_url, f"sdkmessageprocessingstepimages({image_id})")

    body: dict = {
        "name": new_alias,
        "entityalias": new_alias,
        "imagetype": new_type_num,
        "messagepropertyname": current.get("messagepropertyname") or "Target",
        "sdkmessageprocessingstepid@odata.bind": f"/sdkmessageprocessingsteps({step_id})",
    }
    if new_attributes:
        body["attributes"] = new_attributes

    resp = _web_api_post(env_url, "sdkmessageprocessingstepimages", body)
    return {"updated": True, "reference": resp.headers.get("OData-EntityId", "")}


@mcp.tool()
def delete_image(image_id: str, environment: str = "") -> str:
    """Delete a pre/post image from a step, without deleting the step itself."""
    env_url = _resolve_environment(environment)
    _web_api_delete(env_url, f"sdkmessageprocessingstepimages({image_id})")
    return f"Image {image_id} deleted."


# --- tools: assembly/package deletion -------------------------------------------


@mcp.tool()
def delete_assembly(assembly_name_or_id: str, environment: str = "") -> str:
    """Delete a registered PluginAssembly (without a PluginPackage).

    Only works if no SDK message processing steps depend on classes from this assembly
    -- delete the steps first with delete_step(). Dataverse rejects the deletion otherwise.
    """
    env_url = _resolve_environment(environment)
    assembly_id = assembly_name_or_id
    if not _is_guid(assembly_name_or_id):
        matches = _web_api_get(
            env_url,
            "pluginassemblies",
            {"$select": "pluginassemblyid", "$filter": f"name eq '{assembly_name_or_id}'"},
        ).get("value", [])
        if not matches:
            raise CommandError(f"Assembly '{assembly_name_or_id}' not found in {env_url}")
        assembly_id = matches[0]["pluginassemblyid"]
    _web_api_delete(env_url, f"pluginassemblies({assembly_id})")
    return f"Assembly {assembly_name_or_id} deleted."


@mcp.tool()
def delete_package(package_name_or_id: str, environment: str = "") -> str:
    """Delete a registered PluginPackage (Nuget package).

    WARNING: this also deletes every assembly, plug-in class, and step inside the package.
    """
    env_url = _resolve_environment(environment)
    package_id = package_name_or_id
    if not _is_guid(package_name_or_id):
        matches = _web_api_get(
            env_url,
            "pluginpackages",
            {"$select": "pluginpackageid", "$filter": f"name eq '{package_name_or_id}'"},
        ).get("value", [])
        if not matches:
            raise CommandError(f"Package '{package_name_or_id}' not found in {env_url}")
        package_id = matches[0]["pluginpackageid"]
    _web_api_delete(env_url, f"pluginpackages({package_id})")
    return f"Package {package_name_or_id} deleted (along with every assembly/type/step inside it)."


# --- tools: discovery and diagnostics -------------------------------------------


@mcp.tool()
def list_available_messages(entity: str, environment: str = "") -> list[str]:
    """List the Dataverse message names (Create, Update, Delete, Assign, ...) supported by a table.

    Useful to know what to pass as 'message' to create_step() before attempting to register it.
    """
    env_url = _resolve_environment(environment)
    filters = _web_api_get(
        env_url,
        "sdkmessagefilters",
        {
            "$select": "sdkmessagefilterid",
            "$filter": f"primaryobjecttypecode eq '{entity}'",
            "$expand": "sdkmessageid($select=name)",
        },
    ).get("value", [])
    names = sorted({(f.get("sdkmessageid") or {}).get("name") for f in filters if f.get("sdkmessageid")})
    return names


@mcp.tool()
def list_execution_logs(plugin_type_name: str = "", limit: int = 20, environment: str = "") -> list[dict]:
    """Read the latest Plug-in Trace Log entries (Trace()/exception logs from the plug-in).

    plugin_type_name: filters by typename (e.g. 'MyFirstPlugin.Plugin1'); empty = all plug-ins.
    Requires tracing to be enabled in the environment -- see configure_tracing().
    """
    env_url = _resolve_environment(environment)
    params = {
        "$select": "plugintracelogid,typename,messagename,mode,performanceexecutionduration,exceptiondetails,messageblock,createdon",
        "$orderby": "createdon desc",
        "$top": str(limit),
    }
    if plugin_type_name:
        params["$filter"] = f"typename eq '{plugin_type_name}'"
    logs = _web_api_get(env_url, "plugintracelogs", params).get("value", [])
    return [
        {
            "id": log["plugintracelogid"],
            "type": log.get("typename"),
            "message": log.get("messagename"),
            "mode": MODE_LABELS.get(log.get("mode"), log.get("mode")),
            "duration_ms": log.get("performanceexecutionduration"),
            "error": log.get("exceptiondetails"),
            "trace": log.get("messageblock"),
            "created_on": log.get("createdon"),
        }
        for log in logs
    ]


@mcp.tool()
def configure_tracing(level: str, environment: str = "") -> str:
    """Turn the environment's Plug-in Trace Log on/off (required for list_execution_logs to work).

    level: 'Off', 'Exception' (only logs when the plug-in throws an exception), or
      'All' (always logs). Remember to switch back to 'Off' or 'Exception' after debugging --
      logs consume the organization's storage space.
    """
    env_url = _resolve_environment(environment)
    levels = {"off": 0, "exception": 1, "all": 2}
    value = levels.get(level.lower())
    if value is None:
        raise CommandError(f"Invalid level: '{level}'. Use Off, Exception, or All.")
    org_id = _organization_id(env_url)
    _web_api_patch(env_url, f"organizations({org_id})", {"plugintracelogsetting": value})
    return f"Tracing set to '{level}' on {env_url}."


@mcp.tool()
def xray_assembly(assembly_name_or_id: str, include_logs: bool = True, environment: str = "") -> dict:
    """Generate a complete report of a registered plug-in assembly, in a single call:
    assembly metadata, every class (plugintype), every step with ALL its configuration
    (message, entity, stage, mode, rank, filtering attributes, whether it has a
    configuration/secure configuration, impersonation user), and each step's images.

    include_logs: appends, per class, the last 5 Plug-in Trace Log entries (duration and
      error, if any). Only returns something if tracing is enabled -- see configure_tracing().
    """
    env_url = _resolve_environment(environment)

    assembly_filter = f"pluginassemblyid eq {assembly_name_or_id}" if _is_guid(assembly_name_or_id) else f"name eq '{assembly_name_or_id}'"
    matches = _web_api_get(
        env_url,
        "pluginassemblies",
        {
            "$select": (
                "pluginassemblyid,name,version,ismanaged,culture,publickeytoken,sourcetype,"
                "isolationmode,description,createdon,modifiedon,_packageid_value"
            ),
            "$filter": assembly_filter,
        },
    ).get("value", [])
    if not matches:
        raise CommandError(f"Assembly '{assembly_name_or_id}' not found in {env_url}")
    assembly = matches[0]
    assembly_id = assembly["pluginassemblyid"]

    package_name = None
    if assembly.get("_packageid_value"):
        package = _web_api_get(
            env_url, f"pluginpackages({assembly['_packageid_value']})", {"$select": "name"}
        )
        package_name = package.get("name")

    types = _web_api_get(
        env_url,
        "plugintypes",
        {
            "$select": "plugintypeid,typename,friendlyname,description,isworkflowactivity",
            "$filter": f"_pluginassemblyid_value eq {assembly_id}",
        },
    ).get("value", [])

    type_reports = []
    total_steps = 0
    total_images = 0
    for plugin_type in types:
        steps = _web_api_get(
            env_url,
            "sdkmessageprocessingsteps",
            {
                "$select": (
                    "sdkmessageprocessingstepid,name,description,stage,mode,statecode,rank,"
                    "filteringattributes,configuration,_sdkmessageprocessingstepsecureconfigid_value"
                ),
                "$filter": f"_plugintypeid_value eq {plugin_type['plugintypeid']}",
                "$expand": "sdkmessageid($select=name),sdkmessagefilterid($select=primaryobjecttypecode),impersonatinguserid($select=fullname)",
            },
        ).get("value", [])

        step_reports = []
        for st in steps:
            images = _web_api_get(
                env_url,
                "sdkmessageprocessingstepimages",
                {
                    "$select": "sdkmessageprocessingstepimageid,entityalias,imagetype,attributes",
                    "$filter": f"_sdkmessageprocessingstepid_value eq {st['sdkmessageprocessingstepid']}",
                },
            ).get("value", [])
            total_images += len(images)

            step_reports.append(
                {
                    "id": st["sdkmessageprocessingstepid"],
                    "name": st["name"],
                    "description": st.get("description"),
                    "message": (st.get("sdkmessageid") or {}).get("name"),
                    "entity": (st.get("sdkmessagefilterid") or {}).get("primaryobjecttypecode") or "(all)",
                    "stage": STAGE_LABELS.get(st["stage"], st["stage"]),
                    "mode": MODE_LABELS.get(st["mode"], st["mode"]),
                    "enabled": st["statecode"] == 0,
                    "rank": st["rank"],
                    "filtering_attributes": st.get("filteringattributes"),
                    "has_configuration": bool(st.get("configuration")),
                    "has_secure_configuration": bool(st.get("_sdkmessageprocessingstepsecureconfigid_value")),
                    "impersonate_user": (st.get("impersonatinguserid") or {}).get("fullname"),
                    "images": [
                        {
                            "id": img["sdkmessageprocessingstepimageid"],
                            "alias": img["entityalias"],
                            "type": IMAGE_TYPE_LABELS.get(img["imagetype"], img["imagetype"]),
                            "attributes": img.get("attributes") or "(all)",
                        }
                        for img in images
                    ],
                }
            )
        total_steps += len(step_reports)

        type_entry = {
            "id": plugin_type["plugintypeid"],
            "typename": plugin_type["typename"],
            "friendlyname": plugin_type.get("friendlyname"),
            "description": plugin_type.get("description"),
            "is_workflow_activity": plugin_type.get("isworkflowactivity"),
            "steps": step_reports,
        }

        if include_logs:
            logs = _web_api_get(
                env_url,
                "plugintracelogs",
                {
                    "$select": "createdon,messagename,mode,performanceexecutionduration,exceptiondetails",
                    "$filter": f"typename eq '{plugin_type['typename']}'",
                    "$orderby": "createdon desc",
                    "$top": "5",
                },
            ).get("value", [])
            type_entry["recent_executions"] = [
                {
                    "when": log.get("createdon"),
                    "message": log.get("messagename"),
                    "duration_ms": log.get("performanceexecutionduration"),
                    "error": log.get("exceptiondetails"),
                }
                for log in logs
            ]

        type_reports.append(type_entry)

    return {
        "assembly": {
            "id": assembly_id,
            "name": assembly["name"],
            "version": assembly.get("version"),
            "managed": assembly.get("ismanaged"),
            "culture": assembly.get("culture"),
            "public_key_token": assembly.get("publickeytoken"),
            "source": SOURCE_TYPE_LABELS.get(assembly.get("sourcetype"), assembly.get("sourcetype")),
            "isolation": ISOLATION_MODE_LABELS.get(assembly.get("isolationmode"), assembly.get("isolationmode")),
            "description": assembly.get("description"),
            "created_on": assembly.get("createdon"),
            "modified_on": assembly.get("modifiedon"),
            "package": package_name,
        },
        "summary": {
            "total_classes": len(types),
            "total_steps": total_steps,
            "total_images": total_images,
        },
        "classes": type_reports,
    }


if __name__ == "__main__":
    mcp.run()

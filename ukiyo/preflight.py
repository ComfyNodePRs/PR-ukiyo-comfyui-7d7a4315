"""The free local check that runs before any spend.

It answers four questions about a workflow: which custom node packs must be
copied to the GPU, which models can be downloaded there from Hugging Face,
which models must be uploaded from this computer, and which local input
files must be uploaded.
"""
import json

from . import remote

MAX_PROMPT_BYTES = 1024 * 1024
MODEL_INPUTS = ("ckpt_name", "unet_name", "vae_name", "clip_name", "clip_name1", "clip_name2", "clip_name3",
                "lora_name", "control_net_name", "style_model_name", "model_name")


def _is_core(module):
    return module == "nodes" or module.startswith("comfy_extras.")


def _model_links(workflow):
    """Every properties.models entry in the workflow, including inside subgraph definitions."""
    found = {}

    def visit(nodes):
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            for entry in (node.get("properties") or {}).get("models") or []:
                if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                    found.setdefault(entry["name"], entry)
            visit(node.get("nodes"))

    visit(workflow.get("nodes"))
    for subgraph in (workflow.get("definitions") or {}).get("subgraphs") or []:
        if isinstance(subgraph, dict):
            visit(subgraph.get("nodes"))
    return found


def _hub_model(entry, value):
    """The download item for a model link, or the problem code that rules the link out."""
    if entry is None:
        return None, "MODEL_NO_LINK"
    item = {"url": entry.get("url"), "directory": entry.get("directory"), "name": value}
    if not isinstance(item["url"], str) or not item["url"].startswith(remote.MODEL_URL_PREFIX):
        return None, "MODEL_HOST"
    try:
        remote.model_lines([item])
    except remote.RemoteError:
        return None, "MODEL_REFUSED"
    return item, None


MODEL_PROBLEMS = {
    "MODEL_NO_LINK": "The workflow has no download link for the model \"{0}\", and the file is not in your models folder.",
    "MODEL_HOST": "The model \"{0}\" is not hosted on huggingface.co, and the file is not in your models folder.",
    "MODEL_REFUSED": "The link or folder for the model \"{0}\" is not usable, and the file is not in your models folder.",
}


def check(output, workflow, node_modules, input_exists, pack_of=lambda module: None,
          model_file=lambda input_name, value: None):
    """Returns {"ok", "problems": [{code, node, detail}], "models": [{url, directory, name}],
    "packs": [{name, path, nodes}], "uploads": [{directory, name, path, size}],
    "inputs": [{node, input, value}]}.

    pack_of(module) gives {"name", "path"} for the custom node pack a module belongs to, or None.
    model_file(input_name, value) gives {"directory", "path", "size"} for a model file on this
    computer, or None."""
    problems, models, inputs, seen = [], [], [], set()
    packs, uploads = {}, []

    def problem(code, node, detail):
        problems.append({"code": code, "node": node, "detail": detail})

    if len(json.dumps(output)) >= MAX_PROMPT_BYTES:
        problem("PROMPT_TOO_LARGE", None, "This workflow is larger than 1 MiB and cannot be sent.")
    links = _model_links(workflow if isinstance(workflow, dict) else {})
    for node_id, node in output.items():
        class_type = node.get("class_type") if isinstance(node, dict) else None
        module = node_modules.get(class_type)
        if module is None:
            problem("UNKNOWN_NODE", node_id, f"Node {node_id} uses \"{class_type}\", which this ComfyUI does not know.")
        elif module.startswith("comfy_api_nodes"):
            problem("API_NODE", node_id, f"Node {node_id} ({class_type}) is a partner API node; it does not run on a rented GPU.")
        elif not _is_core(module):
            pack = pack_of(module)
            if pack is None:
                problem("CUSTOM_NODE", node_id, f"Node {node_id} ({class_type}) comes from a custom node pack "
                                                "whose folder could not be found on this computer.")
            else:
                try:
                    remote.pack_name(pack["name"])
                except remote.RemoteError:
                    problem("PACK_REFUSED", node_id, f"Node {node_id} ({class_type}) comes from the pack "
                                                     f"\"{pack['name']}\", whose folder name cannot be used on the GPU.")
                else:
                    entry = packs.setdefault(pack["name"], {"name": pack["name"], "path": pack["path"], "nodes": []})
                    if class_type not in entry["nodes"]:
                        entry["nodes"].append(class_type)
        # ComfyUI's own loaders must name a file we can place on the GPU. A custom node may fetch its
        # own models, so for those only a file found on this computer is treated as a model.
        named = MODEL_INPUTS if module is not None and _is_core(module) else ()
        for name, value in ((node.get("inputs") or {}) if isinstance(node, dict) else {}).items():
            if name in named and not isinstance(value, str):
                # The model name comes from another node, so the file cannot be known before spending.
                problem("MODEL_NOT_NAMED", node_id,
                        f"Node {node_id} ({class_type}) takes its model name \"{name}\" from another node. "
                        "Choose the model in the loader itself.")
                continue
            if not isinstance(value, str):
                continue
            if name not in named and input_exists(value):
                inputs.append({"node": node_id, "input": name, "value": value})
                continue
            local = model_file(name, value)
            if name not in named and local is None:
                continue
            # A usable Hugging Face link wins: the GPU downloads far faster than this computer uploads.
            item, code = _hub_model(links.get(value), value)
            if item is not None:
                if (item["directory"], value) not in seen:
                    seen.add((item["directory"], value))
                    models.append(item)
                continue
            if local is None:
                problem(code, node_id, MODEL_PROBLEMS[code].format(value))
                continue
            upload = {"directory": local["directory"], "name": value, "path": local["path"], "size": local["size"]}
            try:
                remote.upload_target(upload)
            except remote.RemoteError:
                problem("MODEL_REFUSED", node_id, f"The folder or file name of the model \"{value}\" cannot be used on the GPU.")
                continue
            if ("upload", upload["directory"], value) not in seen:
                seen.add(("upload", upload["directory"], value))
                uploads.append(upload)
    return {"ok": not problems, "problems": problems, "models": models, "packs": list(packs.values()),
            "uploads": uploads, "inputs": inputs}

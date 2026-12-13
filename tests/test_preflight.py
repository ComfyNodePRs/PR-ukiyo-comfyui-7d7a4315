import copy
import json
import unittest
from pathlib import Path

from ukiyo import preflight

FIXTURES = Path(__file__).parent / "fixtures"
# Node class -> Python module, taken from comfy-local's /object_info (ComfyUI 0.48.0).
MODULES = json.loads((FIXTURES / "node_modules.json").read_text())
EXPECTED = {"flux_schnell": 1, "sdxl_simple_example": 2, "image_qwen_image": 4, "video_wan2_2_14B_t2v": 6}


def load(name):
    data = json.loads((FIXTURES / f"{name}.json").read_text())
    return data["output"], data["workflow"]


def check(output, workflow, exists=lambda value: False):
    return preflight.check(output, workflow, MODULES, exists)


class PreflightTest(unittest.TestCase):
    def test_official_templates_pass_with_every_loader_resolved(self):
        for name, count in EXPECTED.items():
            output, workflow = load(name)
            result = check(output, workflow)
            self.assertEqual((result["ok"], result["problems"]), (True, []), name)
            self.assertEqual(len(result["models"]), count, name)
            loaders = {value for node in output.values() for key, value in node["inputs"].items()
                       if key in preflight.MODEL_INPUTS}
            self.assertEqual({m["name"] for m in result["models"]}, loaders, name)
            for model in result["models"]:
                self.assertTrue(model["url"].startswith("https://huggingface.co/"), model)
                self.assertTrue(model["directory"])
            self.assertEqual(result["inputs"], [])

    def test_loader_nested_in_a_subgraph_is_resolved(self):
        output, workflow = load("image_qwen_image")
        top_level = [m for node in workflow["nodes"] for m in (node.get("properties") or {}).get("models") or []]
        self.assertEqual(top_level, [])
        self.assertTrue(workflow["definitions"]["subgraphs"])
        names = {m["name"]: m["directory"] for m in check(output, workflow)["models"]}
        self.assertEqual(names["qwen_image_vae.safetensors"], "vae")
        self.assertEqual(names["qwen_image_fp8_e4m3fn.safetensors"], "diffusion_models")

    def only_problem(self, result, code):
        self.assertIs(result["ok"], False)
        self.assertEqual([p["code"] for p in result["problems"]], [code])
        return result["problems"][0]

    def test_custom_node_is_named(self):
        output, workflow = load("flux_schnell")
        output["99"] = {"class_type": "SaveImageWebsocket", "inputs": {}}
        problem = self.only_problem(check(output, workflow), "CUSTOM_NODE")
        self.assertEqual(problem["node"], "99")
        self.assertIn("SaveImageWebsocket", problem["detail"])

    def test_partner_api_node_is_named(self):
        api_class = next(k for k, v in MODULES.items() if v.startswith("comfy_api_nodes"))
        output, workflow = load("flux_schnell")
        output["98"] = {"class_type": api_class, "inputs": {}}
        problem = self.only_problem(check(output, workflow), "API_NODE")
        self.assertEqual(problem["node"], "98")
        self.assertIn(api_class, problem["detail"])

    def test_unknown_node_is_named(self):
        output, workflow = load("flux_schnell")
        output["97"] = {"class_type": "NodeFromAPackNobodyHas", "inputs": {}}
        problem = self.only_problem(check(output, workflow), "UNKNOWN_NODE")
        self.assertIn("NodeFromAPackNobodyHas", problem["detail"])

    def test_model_without_a_link_is_named(self):
        output, workflow = load("flux_schnell")
        loader = next(k for k, v in output.items() if v["class_type"] == "CheckpointLoaderSimple")
        output[loader]["inputs"]["ckpt_name"] = "my_private_model.safetensors"
        result = check(output, workflow)
        problem = self.only_problem(result, "MODEL_NO_LINK")
        self.assertEqual(problem["node"], loader)
        self.assertIn("my_private_model.safetensors", problem["detail"])
        self.assertEqual(result["models"], [])

    def test_model_name_supplied_by_another_node_is_refused(self):
        output, workflow = load("flux_schnell")
        loader = next(k for k, v in output.items() if v["class_type"] == "CheckpointLoaderSimple")
        output["100"] = {"class_type": "PrimitiveString", "inputs": {"value": "missing_private_model.safetensors"}}
        output["101"] = {"class_type": "ComfySwitchNode", "inputs": {"switch": False, "on_false": ["100", 0], "on_true": ["100", 0]}}
        for linked in (["101", 0], ["100", 0], 7, None, {"a": 1}):
            output[loader]["inputs"]["ckpt_name"] = linked
            result = check(output, workflow)
            problem = self.only_problem(result, "MODEL_NOT_NAMED")
            self.assertEqual(problem["node"], loader)
            self.assertIn("ckpt_name", problem["detail"])
            self.assertEqual(result["models"], [])

    def test_model_on_another_host_is_named(self):
        for url in ("https://civitai.com/api/download/models/1", "http://huggingface.co/x/y", None,
                    "https://huggingface.co.evil.example/x"):
            output, workflow = load("flux_schnell")
            workflow = copy.deepcopy(workflow)
            for node in workflow["nodes"]:
                for entry in (node.get("properties") or {}).get("models") or []:
                    entry["url"] = url
            problem = self.only_problem(check(output, workflow), "MODEL_HOST")
            self.assertIn("flux1-schnell-fp8.safetensors", problem["detail"])

    def test_unsafe_model_folder_is_refused(self):
        output, workflow = load("flux_schnell")
        for node in workflow["nodes"]:
            for entry in (node.get("properties") or {}).get("models") or []:
                entry["directory"] = "../../etc"
        self.only_problem(check(output, workflow), "MODEL_REFUSED")

    def test_oversize_prompt_is_refused(self):
        output, workflow = load("flux_schnell")
        text_node = next(v for v in output.values() if v["class_type"] == "CLIPTextEncode")
        text_node["inputs"]["text"] = "x" * (1024 * 1024)
        self.only_problem(check(output, workflow), "PROMPT_TOO_LARGE")
        text_node["inputs"]["text"] = "x" * 1000
        self.assertTrue(check(output, workflow)["ok"])

    def test_load_image_value_is_listed_as_an_input(self):
        output, workflow = load("flux_schnell")
        output["50"] = {"class_type": "LoadImage", "inputs": {"image": "photo.png"}}
        output["51"] = {"class_type": "LoadImageMask", "inputs": {"image": "clipspace/mask.png [input]", "channel": "alpha"}}
        result = check(output, workflow, exists=lambda value: value in ("photo.png", "clipspace/mask.png [input]"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["inputs"], [{"node": "50", "input": "image", "value": "photo.png"},
                                            {"node": "51", "input": "image", "value": "clipspace/mask.png [input]"}])

    def test_model_names_and_links_are_never_treated_as_inputs(self):
        output, workflow = load("sdxl_simple_example")
        result = check(output, workflow, exists=lambda value: True)
        listed = {(i["node"], i["input"]) for i in result["inputs"]}
        for node_id, node in output.items():
            for key in node["inputs"]:
                if key in preflight.MODEL_INPUTS:
                    self.assertNotIn((node_id, key), listed)


PACK = {"name": "ComfyUI-Example-Pack", "path": "/somewhere/custom_nodes/ComfyUI-Example-Pack"}
PACK_MODULES = {**MODULES, "ExampleNode": "custom_nodes.ComfyUI-Example-Pack", "ExampleLoader": "custom_nodes.ComfyUI-Example-Pack"}


def local_models(files):
    """A stand-in for the models folder: {name: (directory, size)}."""
    def find(input_name, value):
        if value in files:
            directory, size = files[value]
            return {"directory": directory, "path": "/models/" + directory + "/" + value, "size": size}
        return None
    return find


class PacksAndUploadsTest(unittest.TestCase):
    def run_check(self, output, workflow, packs=None, files=None, modules=PACK_MODULES):
        return preflight.check(output, workflow, modules, lambda value: False,
                               (lambda module: (packs or {}).get(module)), local_models(files or {}))

    def test_custom_node_pack_is_listed_once_with_its_nodes(self):
        output, workflow = load("flux_schnell")
        output["90"] = {"class_type": "ExampleNode", "inputs": {}}
        output["91"] = {"class_type": "ExampleLoader", "inputs": {}}
        output["92"] = {"class_type": "ExampleNode", "inputs": {}}
        result = self.run_check(output, workflow, packs={"custom_nodes.ComfyUI-Example-Pack": PACK})
        self.assertEqual((result["ok"], result["problems"]), (True, []))
        self.assertEqual(result["packs"], [{**PACK, "nodes": ["ExampleNode", "ExampleLoader"]}])

    def test_pack_whose_folder_is_missing_is_named(self):
        output, workflow = load("flux_schnell")
        output["90"] = {"class_type": "ExampleNode", "inputs": {}}
        result = self.run_check(output, workflow)
        self.assertEqual([p["code"] for p in result["problems"]], ["CUSTOM_NODE"])
        self.assertIn("ExampleNode", result["problems"][0]["detail"])
        self.assertEqual(result["packs"], [])

    def test_pack_with_an_unusable_folder_name_is_refused(self):
        output, workflow = load("flux_schnell")
        output["90"] = {"class_type": "ExampleNode", "inputs": {}}
        for name in ("my pack", "a;b", ".hidden", "a/b", "$(x)", ""):
            result = self.run_check(output, workflow, packs={"custom_nodes.ComfyUI-Example-Pack": {"name": name, "path": "/x"}})
            self.assertEqual([p["code"] for p in result["problems"]], ["PACK_REFUSED"], name)

    def test_partner_and_unknown_nodes_are_still_refused(self):
        api_class = next(k for k, v in MODULES.items() if v.startswith("comfy_api_nodes"))
        output, workflow = load("flux_schnell")
        output["98"] = {"class_type": api_class, "inputs": {}}
        output["97"] = {"class_type": "NodeNobodyHas", "inputs": {}}
        result = self.run_check(output, workflow, packs={"custom_nodes.ComfyUI-Example-Pack": PACK})
        self.assertEqual(sorted(p["code"] for p in result["problems"]), ["API_NODE", "UNKNOWN_NODE"])

    def loader(self, output):
        return next(k for k, v in output.items() if v["class_type"] == "CheckpointLoaderSimple")

    def test_linked_model_is_downloaded_even_when_the_file_is_also_local(self):
        output, workflow = load("flux_schnell")
        name = output[self.loader(output)]["inputs"]["ckpt_name"]
        result = self.run_check(output, workflow, files={name: ("checkpoints", 5)})
        self.assertTrue(result["ok"])
        self.assertEqual([m["name"] for m in result["models"]], [name])
        self.assertEqual(result["uploads"], [])

    def test_model_without_a_link_is_uploaded_from_this_computer(self):
        output, workflow = load("flux_schnell")
        output[self.loader(output)]["inputs"]["ckpt_name"] = "sub/my private (v2).safetensors"
        output["80"] = {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "sub/my private (v2).safetensors"}}
        result = self.run_check(output, workflow, files={"sub/my private (v2).safetensors": ("checkpoints", 123)})
        self.assertEqual((result["ok"], result["models"]), (True, []))
        self.assertEqual(result["uploads"], [{"directory": "checkpoints", "name": "sub/my private (v2).safetensors",
                                              "path": "/models/checkpoints/sub/my private (v2).safetensors", "size": 123}])

    def test_model_with_an_unusable_link_is_uploaded_when_local(self):
        output, workflow = load("flux_schnell")
        name = output[self.loader(output)]["inputs"]["ckpt_name"]
        workflow = copy.deepcopy(workflow)
        for node in workflow["nodes"]:
            for entry in (node.get("properties") or {}).get("models") or []:
                entry["url"] = "https://civitai.com/api/download/models/1"
        result = self.run_check(output, workflow, files={name: ("checkpoints", 9)})
        self.assertTrue(result["ok"])
        self.assertEqual([(u["name"], u["size"]) for u in result["uploads"]], [(name, 9)])
        self.assertEqual(self.run_check(output, workflow)["problems"][0]["code"], "MODEL_HOST")

    def test_model_in_neither_place_is_still_refused_by_name(self):
        output, workflow = load("flux_schnell")
        output[self.loader(output)]["inputs"]["ckpt_name"] = "nowhere.safetensors"
        result = self.run_check(output, workflow)
        self.assertEqual([p["code"] for p in result["problems"]], ["MODEL_NO_LINK"])
        self.assertIn("nowhere.safetensors", result["problems"][0]["detail"])
        self.assertIn("not in your models folder", result["problems"][0]["detail"])

    def test_custom_node_model_is_uploaded_only_when_the_file_is_local(self):
        output, workflow = load("flux_schnell")
        output["90"] = {"class_type": "ExampleLoader", "inputs": {"model_name": "org/fetched-by-the-node", "weights": "detector.pt",
                                                                 "ckpt_name": ["91", 0], "mode": "fast"}}
        result = self.run_check(output, workflow, packs={"custom_nodes.ComfyUI-Example-Pack": PACK},
                                files={"detector.pt": ("ultralytics/bbox", 77)})
        self.assertEqual((result["ok"], result["problems"]), (True, []))
        self.assertEqual(result["uploads"], [{"directory": "ultralytics/bbox", "name": "detector.pt",
                                              "path": "/models/ultralytics/bbox/detector.pt", "size": 77}])

    def test_upload_with_an_unsafe_folder_or_name_is_refused(self):
        output, workflow = load("flux_schnell")
        for directory, name, size in (("../etc", "a.safetensors", 1), ("check points", "a.safetensors", 1),
                                      ("checkpoints", "../a.safetensors", 1), ("checkpoints", "a\nb.safetensors", 1),
                                      ("checkpoints", "a.safetensors", 0)):
            output[self.loader(output)]["inputs"]["ckpt_name"] = name
            result = self.run_check(output, workflow, files={name: (directory, size)})
            self.assertEqual([p["code"] for p in result["problems"]], ["MODEL_REFUSED"], (directory, name))
            self.assertEqual(result["uploads"], [])


class FinderTest(unittest.TestCase):
    def test_pack_finder_resolves_folders_and_single_files(self):
        import os, tempfile
        from ukiyo import routes
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "ComfyUI-Pack.v2"))
            open(os.path.join(root, "single.py"), "w").close()
            find = routes.pack_finder(lambda: [root])
            self.assertEqual(find("custom_nodes.ComfyUI-Pack.v2"), {"name": "ComfyUI-Pack.v2", "path": os.path.join(root, "ComfyUI-Pack.v2")})
            self.assertEqual(find("custom_nodes.single"), {"name": "single.py", "path": os.path.join(root, "single.py")})
            for module in ("custom_nodes.missing", "nodes", "comfy_extras.nodes_x", "custom_nodes.", None):
                self.assertIsNone(find(module), module)

    def test_model_finder_gives_the_folder_the_gpu_should_use(self):
        import os, tempfile
        from ukiyo import routes
        with tempfile.TemporaryDirectory() as work:
            models = os.path.join(work, "models")
            elsewhere = os.path.join(work, "elsewhere")
            folders = {"checkpoints": [os.path.join(models, "checkpoints")],
                       "diffusion_models": [os.path.join(models, "unet"), os.path.join(models, "diffusion_models")],
                       "ultralytics_bbox": [os.path.join(models, "ultralytics", "bbox")],
                       "loras": [elsewhere], "custom_nodes": [os.path.join(work, "custom_nodes")]}
            for paths in folders.values():
                for path in paths:
                    os.makedirs(path, exist_ok=True)
            def write(path, size):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as handle:
                    handle.write(b"x" * size)
            write(os.path.join(models, "checkpoints", "sub", "a.safetensors"), 3)
            write(os.path.join(models, "unet", "b.safetensors"), 4)
            write(os.path.join(models, "ultralytics", "bbox", "c.pt"), 5)
            write(os.path.join(elsewhere, "d.safetensors"), 6)
            write(os.path.join(models, "checkpoints", "same.safetensors"), 1)
            write(os.path.join(elsewhere, "same.safetensors"), 2)
            write(os.path.join(work, "custom_nodes", "pack.py"), 7)
            def full_path(category, name):
                for base in folders[category]:
                    if os.path.isfile(os.path.join(base, name)):
                        return os.path.join(base, name)
                return None
            find = routes.model_finder(lambda: list(folders), folders.get, full_path, models)
            got = lambda *args: (lambda r: r and (r["directory"], r["size"]))(find(*args))
            self.assertEqual(got("ckpt_name", "sub/a.safetensors"), ("checkpoints", 3))
            self.assertEqual(got("unet_name", "b.safetensors"), ("unet", 4))
            self.assertEqual(got("anything", "c.pt"), ("ultralytics/bbox", 5))
            self.assertEqual(got("lora_name", "d.safetensors"), ("loras", 6))        # outside the models folder
            self.assertEqual(got("lora_name", "same.safetensors"), ("loras", 2))      # the loader's own folder first
            self.assertEqual(got("ckpt_name", "same.safetensors"), ("checkpoints", 1))
            for value in ("", "  ", "missing.safetensors", "sub", "pack.py", "a\0b", 5):
                self.assertIsNone(find("ckpt_name", value), value)


class InputFileCheckTest(unittest.TestCase):
    """Found in the live test: ComfyUI's own check accepts "", which is the input folder itself."""

    def test_only_a_real_file_counts_as_an_input(self):
        import os, tempfile
        from ukiyo import routes
        with tempfile.TemporaryDirectory() as folder:
            open(os.path.join(folder, "photo.png"), "wb").close()
            os.mkdir(os.path.join(folder, "sub"))
            exists = routes.input_file_check(lambda value: os.path.join(folder, value))
            self.assertTrue(exists("photo.png"))
            for value in ("", "   ", "sub", "missing.png", "a\0b"):
                self.assertFalse(exists(value), value)

    def test_empty_prompt_text_is_not_an_upload(self):
        import os, tempfile
        from ukiyo import routes
        with tempfile.TemporaryDirectory() as folder:
            exists = routes.input_file_check(lambda value: os.path.join(folder, value))
            output = {"1": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["2", 1]}}}
            result = preflight.check(output, {"nodes": []}, {"CLIPTextEncode": "nodes"}, exists)
            self.assertEqual(result["inputs"], [])


if __name__ == "__main__":
    unittest.main()

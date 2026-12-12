from .nodes_krea2 import Krea2PromptPicker, startup_check
from .nodes_zimage import (
    ZImagePromptGeneratorNode,
    ZImagePromptLoaderNode,
    ZImageFashionPresetLoaderNode,
)
from .nodes_nsfw import SunsetNSPromptSelector
from .nodes_lr import SunsetLRPromptBuilder
from . import k2_gallery
from .nodes_gallery_save import LuoriGallerySaver

# 取词/构建类节点：ComfyUI 命中缓存时不会重新执行，也就不会再发 "executed" 事件，
# 节点面板上的文字只在第一次运行时出现、之后不再刷新。标上 HAS_INTERMEDIATE_OUTPUT，
# ComfyUI 就会把上一次缓存的 UI 文本回放给前端（execution.py 的 emit_cached_output）。
for _ui_cls in (
    Krea2PromptPicker,
    ZImagePromptGeneratorNode,
    ZImagePromptLoaderNode,
    ZImageFashionPresetLoaderNode,
    SunsetNSPromptSelector,
    SunsetLRPromptBuilder,
):
    _ui_cls.HAS_INTERMEDIATE_OUTPUT = True
del _ui_cls

__version__ = "1.1.0"

NODE_CLASS_MAPPINGS = {
    "Krea2PromptPicker": Krea2PromptPicker,
    "ZImagePromptGeneratorNode": ZImagePromptGeneratorNode,
    "ZImagePromptLoaderNode": ZImagePromptLoaderNode,
    "ZImageFashionPresetLoaderNode": ZImageFashionPresetLoaderNode,
    "SunsetNSPromptSelector": SunsetNSPromptSelector,
    "SunsetLRPromptBuilder": SunsetLRPromptBuilder,
    "LuoriGallerySaver": LuoriGallerySaver,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "Krea2PromptPicker": "✨落日-最强-文生图",
    "ZImagePromptGeneratorNode": "✨ 落日-倾向摄影提示词-搭配",
    "ZImagePromptLoaderNode": "✨ 落日-文生图",
    "ZImageFashionPresetLoaderNode": "👗 落日-穿搭预设选择",
    "SunsetNSPromptSelector": "✨落日-19+提示词自选-搭配",
    "SunsetLRPromptBuilder": "✨ 落日-权威摄影-提示词自选搭配",
    "LuoriGallerySaver": "✨落日-词图库存档",
}

WEB_DIRECTORY = "./web"

try:
    startup_check()
except Exception as _e:
    print("[Sunset] 词库自检跳过了：%s" % _e)

__all__ = [
    "NODE_CLASS_MAPPINGS",
    "NODE_DISPLAY_NAME_MAPPINGS",
    "WEB_DIRECTORY",
    "__version__",
]

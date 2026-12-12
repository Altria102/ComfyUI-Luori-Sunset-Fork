/*
 * executed_shim.js
 *
 * 补 ComfyUI 前端的一条漏：收到 websocket 的 `executed` 之后，App 内部会先做
 * 「作业归属校验」（rememberStampAndCheckOutputOwner = 活动工作流归属 && prompt_id === 当前活动作业），
 * 校验不通过就直接 return —— 连 app.nodeOutputs 都不写，node.onExecuted 一个都不会被调用。
 * 结果：抽卡 / 只跑到某个节点这类短执行里，所有自定义节点（本插件的、别的插件的，
 * 比如 TE_MAN 的「TEXT展示」）面板一起不刷新。
 *
 * 这里直接监听原始 `executed` 事件，若 App 这一轮没调过 onExecuted，就补调一次。
 * 判定方式：包一层计数，App 调用时会自增；延迟到本轮同步监听器全部走完再比对，
 * 所以无论本扩展的监听器注册在 App 之前还是之后都不会误判、也不会重复调用。
 */
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

let SEQ = 0;

const findNode = (id) => {
  try {
    const graph = app.graph;
    if (!graph) return null;
    if (typeof graph.getNodeById === "function") {
      return graph.getNodeById(Number(id)) || graph.getNodeById(id) || null;
    }
    return (graph._nodes || []).find((n) => String(n.id) === String(id)) || null;
  } catch (e) {
    return null;
  }
};

app.registerExtension({
  name: "luorisunset.ExecutedShim",

  nodeCreated(node) {
    if (!node || node.__luoriExecWrapped) return;
    node.__luoriExecWrapped = true;
    const prev = node.onExecuted;
    if (typeof prev === "function") {
      node.onExecuted = function (...args) {
        node.__luoriExecSeq = ++SEQ;
        return prev.apply(this, args);
      };
    }
  },

  setup() {
    api.addEventListener("executed", (ev) => {
      const detail = (ev && ev.detail) || ev;
      if (!detail || detail.node == null) return;
      const node = findNode(detail.node);
      if (!node || typeof node.onExecuted !== "function") return;
      const before = node.__luoriExecSeq || 0;
      setTimeout(() => {
        if ((node.__luoriExecSeq || 0) !== before) return;
        node.__luoriExecSeq = ++SEQ;
        try {
          node.onExecuted(detail.output || detail);
        } catch (e) {
          console.warn("[LuoriSunset] onExecuted 补调用失败", e);
        }
      }, 0);
    });
  },
});

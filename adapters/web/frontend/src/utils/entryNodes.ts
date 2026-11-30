// 会话入口节点：新会话的默认入口、节点选择器、客户端设置里可选的节点都用这一份规则。
// 入口是 AI 节点里不是 system.*、也没有被其他节点作为委派目标引用的那些；被委派的子节点
// （如 bootstrap.cmd_reviewer 会把收到的指令当 shell 命令执行）只该由调用方节点派活。
import type { NodeDef } from '../types';

export function entryNodes<T extends NodeDef>(nodes: readonly T[]): T[] {
  const delegated = new Set<string>();
  for (const node of nodes) {
    for (const target of node.delegate_targets || []) delegated.add(target);
  }
  return nodes.filter((node) => node.type === 'ai' && !node.id.startsWith('system.') && !delegated.has(node.id));
}

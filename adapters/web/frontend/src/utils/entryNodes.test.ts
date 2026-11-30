import { describe, expect, it } from 'vitest';

import type { NodeDef } from '../types';
import { entryNodes } from './entryNodes';

const node = (id: string, extra: Partial<NodeDef> = {}): NodeDef => ({ id, type: 'ai', ...extra } as NodeDef);

describe('entryNodes', () => {
  it('drops delegated children and system nodes, so the alphabetically-first delegate never becomes the default entry', () => {
    const nodes = [
      node('bootstrap.cmd_reviewer'),
      node('bootstrap.shell_orchestrator', { delegate_targets: ['bootstrap.cmd_reviewer'] }),
      node('system.compactor'),
      node('tool.x', { type: 'tool' } as Partial<NodeDef>),
    ];
    expect(entryNodes(nodes).map((n) => n.id)).toEqual(['bootstrap.shell_orchestrator']);
  });
});

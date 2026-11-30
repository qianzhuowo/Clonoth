import { describe, expect, it } from 'vitest';

import { QQ_FACES, findFace, searchFaces } from './qqFaces';

describe('qqFaces', () => {
  it('ids are unique digits that the backend accepts (qq.receipt.*_emoji)', () => {
    const ids = QQ_FACES.map((face) => face.id);
    expect(new Set(ids).size).toBe(ids.length);
    expect(ids.every((id) => /^\d{1,10}$/.test(id))).toBe(true);
  });

  it('default processing emoji is listed and emoji ids are code points', () => {
    expect(findFace('281')?.name).toBe('无眼笑');
    const rose = searchFaces('🌹')[0];
    expect(rose.name).toBe('玫瑰');
    expect(rose.id).toBe(String('🌹'.codePointAt(0)));
  });

  it('search matches name or id, exact id first', () => {
    expect(searchFaces('')).toHaveLength(QQ_FACES.length);
    expect(searchFaces('76')[0].id).toBe('76');
    expect(searchFaces('不存在的表情')).toEqual([]);
  });
});

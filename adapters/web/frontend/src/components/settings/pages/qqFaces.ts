// QQ 表情回应可用的表情：id → 名称。数据见 qqFaces.json（来源 koishijs/QFace，MIT；只取未隐藏的
// 系统表情与单码点 Unicode emoji，约 6 KB）。图片不打包：系统表情从 QFace 的公开站点加载，
// 加载失败时只显示名称；emoji 直接用字符显示。set_msg_emoji_like 的 emoji_id 对系统表情是表情 id，
// 对 emoji 是十进制码点。
import data from './qqFaces.json';

export interface QQFace {
  id: string;
  name: string;
  /** 系统表情的图片地址；emoji 为空，用 char 显示。 */
  image: string;
  char: string;
}

const IMAGE_BASE = 'https://koishi.js.org/QFace/assets/qq_emoji';

export const QQ_FACES: QQFace[] = [
  ...data.faces.map(([id, name]) => ({ id, name, image: `${IMAGE_BASE}/${id}/png/${id}.png`, char: '' })),
  ...data.emojis.map(([id, name]) => ({ id, name, image: '', char: String.fromCodePoint(Number(id)) })),
];

const BY_ID = new Map(QQ_FACES.map((face) => [face.id, face]));

export function findFace(id: string): QQFace | undefined {
  return BY_ID.get(id.trim());
}

/** 按名称或 id 过滤；id 完全相同的排最前。 */
export function searchFaces(query: string): QQFace[] {
  const q = query.trim().toLowerCase();
  if (!q) return QQ_FACES;
  const hits = QQ_FACES.filter((face) => face.id === q || face.name.toLowerCase().includes(q) || face.char === q);
  return hits.sort((a, b) => Number(b.id === q) - Number(a.id === q));
}

// 三态表情的选择器：网格显示表情图片 + 名称 + id，可搜索，点选即填入；输入框仍可手填 id。
import { useMemo, useState } from 'react';

import { Button, Modal } from '../../common';
import { findFace, searchFaces, type QQFace } from './qqFaces';
import { TextInput } from './settingsPagePrimitives';

const FaceGlyph = ({ face, size }: { face: QQFace; size: string }) => {
  const [broken, setBroken] = useState(false);
  if (face.char) return <span className={`${size} inline-flex items-center justify-center text-xl leading-none`}>{face.char}</span>;
  if (broken) return null;
  return <img src={face.image} alt="" loading="lazy" className={`${size} object-contain`} onError={() => setBroken(true)} />;
};

export const QQFacePicker = ({ id, value, placeholder, onChange }: {
  id: string;
  value: string;
  placeholder?: string;
  onChange: (value: string) => void;
}) => {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const faces = useMemo(() => searchFaces(query), [query]);
  const current = value ? findFace(value) : undefined;

  const pick = (face: QQFace | null) => {
    onChange(face ? face.id : '');
    setOpen(false);
  };

  return (
    <div>
      <div className="flex items-center gap-2">
        {current && <FaceGlyph face={current} size="h-8 w-8 shrink-0" />}
        <TextInput id={id} value={value} placeholder={placeholder} onChange={(e) => onChange(e.target.value.trim())} />
        <Button onClick={() => { setQuery(''); setOpen(true); }}>选择</Button>
      </div>
      <p className="mt-1 text-[0.7rem] text-[var(--duties-tertiary)]">{current ? current.name : value ? '不在内置表里的 id' : ''}</p>
      <Modal open={open} onClose={() => setOpen(false)} title="选择表情" subtitle="点选填入；图片加载失败时只显示名称" maxWidth="max-w-3xl">
        <div className="space-y-3">
          <TextInput autoFocus value={query} placeholder="搜索名称或 id" onChange={(e) => setQuery(e.target.value)} />
          <div className="grid max-h-[60vh] grid-cols-4 gap-1 overflow-y-auto sm:grid-cols-6">
            <button
              type="button"
              onClick={() => pick(null)}
              className="flex flex-col items-center justify-center border border-[var(--duties-border)] p-2 text-xs text-[var(--duties-secondary)] hover:border-[var(--duties-text)]"
            >
              不贴表情
            </button>
            {faces.map((face) => (
              <button
                key={face.id}
                type="button"
                title={`${face.name}（${face.id}）`}
                onClick={() => pick(face)}
                className={`flex flex-col items-center gap-1 border p-2 hover:border-[var(--duties-text)] ${
                  face.id === value ? 'border-[var(--duties-text)]' : 'border-[var(--duties-border)]'
                }`}
              >
                <FaceGlyph face={face} size="h-8 w-8" />
                <span className="w-full truncate text-center text-xs text-[var(--duties-text)]">{face.name}</span>
                <span className="font-mono text-[0.65rem] text-[var(--duties-tertiary)]">{face.id}</span>
              </button>
            ))}
          </div>
        </div>
      </Modal>
    </div>
  );
};

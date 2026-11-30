import { useEffect, useState } from 'react';

import {
  getAudioConfig,
  updateAudioConfig,
  type AudioConfigPublic,
  type AudioConfigUpdate,
} from '../../../api/supervisorClient';
import { useSettingsStore } from '../../../store/settingsStore';
import { errorText, notify } from '../../../store/toastStore';
import { Button } from '../../common';

// data/config.yaml `audio` block: default TTS backend, Mimo (ASR + TTS), local Ryza ONNX TTS.
// A backend without a block is not enabled; GET /v1/audio/tts/backends lists the enabled ones.

type MimoForm = {
  base_url: string;
  api_key: string;
  asr_path: string;
  asr_model: string;
  asr_language: string;
  tts_path: string;
  tts_model: string;
  tts_voice: string;
  tts_format: string;
  timeout: string;
  ffmpeg_path: string;
};

type RyzaForm = {
  package_dir: string;
  device: string;
  default_voice: string;
  seed: string;
  idle_unload_sec: string;
  validate_hashes: boolean;
};

const MIMO_DEFAULTS: MimoForm = {
  base_url: 'https://api.xiaomimimo.com',
  api_key: '',
  asr_path: '/v1/chat/completions',
  asr_model: 'mimo-v2.5-asr',
  asr_language: 'auto',
  tts_path: '/v1/chat/completions',
  tts_model: 'mimo-v2.5-tts',
  tts_voice: 'mimo_default',
  tts_format: 'wav',
  timeout: '60',
  ffmpeg_path: '',
};

const RYZA_DEFAULTS: RyzaForm = {
  package_dir: '',
  device: 'cpu',
  default_voice: 'normal_cn',
  seed: '42',
  idle_unload_sec: '300',
  validate_hashes: false,
};

const MIMO_VOICES = [
  { value: 'mimo_default', label: 'MiMo 默认' },
  { value: '冰糖', label: '冰糖（中文女声）' },
  { value: '茉莉', label: '茉莉（中文女声）' },
  { value: '苏打', label: '苏打（中文男声）' },
  { value: '白桦', label: '白桦（中文男声）' },
  { value: 'Mia', label: 'Mia（英文女声）' },
  { value: 'Chloe', label: 'Chloe（英文女声）' },
  { value: 'Milo', label: 'Milo（英文男声）' },
  { value: 'Dean', label: 'Dean（英文男声）' },
];
const RYZA_VOICES = ['normal_cn', 'normal_ja', 'whisper_cn', 'whisper_ja'].map(value => ({ value, label: value }));
const RYZA_DEVICES = ['cpu', 'cuda', 'hybrid'].map(value => ({ value, label: value }));

function mimoForm(cfg: AudioConfigPublic): MimoForm {
  const m = cfg.mimo;
  if (!m) return MIMO_DEFAULTS;
  return {
    base_url: m.base_url || MIMO_DEFAULTS.base_url,
    api_key: '',
    asr_path: m.asr_path || MIMO_DEFAULTS.asr_path,
    asr_model: m.asr_model || MIMO_DEFAULTS.asr_model,
    asr_language: m.asr_language || MIMO_DEFAULTS.asr_language,
    tts_path: m.tts_path || MIMO_DEFAULTS.tts_path,
    tts_model: m.tts_model || MIMO_DEFAULTS.tts_model,
    tts_voice: m.tts_voice || MIMO_DEFAULTS.tts_voice,
    tts_format: m.tts_format || MIMO_DEFAULTS.tts_format,
    timeout: m.timeout || MIMO_DEFAULTS.timeout,
    ffmpeg_path: m.ffmpeg_path || '',
  };
}

function ryzaForm(cfg: AudioConfigPublic): RyzaForm {
  const r = cfg.ryza_onnx;
  if (!r) return RYZA_DEFAULTS;
  return {
    package_dir: r.package_dir,
    device: r.device,
    default_voice: r.default_voice,
    seed: String(r.seed),
    idle_unload_sec: String(r.idle_unload_sec),
    validate_hashes: r.validate_hashes,
  };
}

export const AudioSettingsPage = () => {
  const { adminToken, isAuthenticated } = useSettingsStore();
  const [defaultBackend, setDefaultBackend] = useState('');
  const [mimoOn, setMimoOn] = useState(false);
  const [ryzaOn, setRyzaOn] = useState(false);
  const [mimo, setMimo] = useState<MimoForm>(MIMO_DEFAULTS);
  const [ryza, setRyza] = useState<RyzaForm>(RYZA_DEFAULTS);
  const [redactedKey, setRedactedKey] = useState('');
  const [keyPresent, setKeyPresent] = useState(false);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);

  const apply = (cfg: AudioConfigPublic) => {
    setDefaultBackend(cfg.default || '');
    setMimoOn(Boolean(cfg.mimo));
    setRyzaOn(Boolean(cfg.ryza_onnx));
    setMimo(mimoForm(cfg));
    setRyza(ryzaForm(cfg));
    setRedactedKey(cfg.mimo?.api_key || '');
    setKeyPresent(Boolean(cfg.mimo?.api_key_present));
  };

  const load = async () => {
    if (!adminToken || !isAuthenticated) return;
    setLoading(true);
    try {
      apply(await getAudioConfig(adminToken));
    } catch (err) {
      notify.error(errorText(err, '读取语音配置失败'));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void load();
  }, [adminToken, isAuthenticated]);

  const enabled = [...(mimoOn ? ['mimo'] : []), ...(ryzaOn ? ['ryza_onnx'] : [])];

  const save = async () => {
    if (!adminToken) return;
    setSaving(true);
    try {
      const payload: AudioConfigUpdate = { remove: [] };
      if (mimoOn) {
        const { api_key, ...rest } = mimo;
        payload.mimo = api_key.trim() ? { ...rest, api_key: api_key.trim() } : rest;
      } else {
        payload.remove!.push('mimo');
      }
      if (ryzaOn) {
        payload.ryza_onnx = {
          package_dir: ryza.package_dir,
          device: ryza.device,
          default_voice: ryza.default_voice,
          seed: Number(ryza.seed),
          idle_unload_sec: Number(ryza.idle_unload_sec),
          validate_hashes: ryza.validate_hashes,
        };
      } else {
        payload.remove!.push('ryza_onnx');
      }
      payload.default = enabled.includes(defaultBackend) ? defaultBackend : (enabled[0] || '');
      apply(await updateAudioConfig(adminToken, payload));
      notify.success('已保存语音配置。');
    } catch (err) {
      notify.error(errorText(err, '保存语音配置失败'));
    } finally {
      setSaving(false);
    }
  };

  if (!isAuthenticated) {
    return (
      <section className="mx-auto flex h-full max-w-3xl flex-col overflow-y-auto p-4 sm:p-6">
        <div className="border border-[var(--duties-border)] p-4 text-sm text-[var(--duties-secondary)]">
          请先在“通用”页面登录管理员令牌，然后再配置语音服务。
        </div>
      </section>
    );
  }

  const setM = (key: keyof MimoForm, value: string) => setMimo(prev => ({ ...prev, [key]: value }));
  const setR = (key: keyof RyzaForm, value: string | boolean) => setRyza(prev => ({ ...prev, [key]: value }));

  return (
    <section className="mx-auto flex h-full max-w-3xl flex-col overflow-y-auto p-4 sm:p-6">
      <div className="mb-5">
        <p className="font-mono text-[0.6rem] uppercase tracking-[0.22em] text-[var(--duties-tertiary)]">设置</p>
        <h2 className="mt-1 font-mono text-xl font-semibold tracking-[-0.04em]">语音</h2>
        <p className="mt-2 max-w-xl text-sm text-[var(--duties-secondary)]">
          语音转写（ASR）与语音合成（TTS）。保存后写入 data/config.yaml 的 audio 段并立即生效；未启用的后端不会加载。
          回复里用 &lt;tts voice="" instruction="" backend=""&gt;正文&lt;/tts&gt; 标出要朗读的内容，属性均可省略。
        </p>
      </div>

      <div className="space-y-4">
        <div className="border border-[var(--duties-border)] p-4">
          <SelectField
            label="默认 TTS 后端"
            options={enabled.length ? enabled.map(value => ({ value, label: value })) : [{ value: '', label: '（未启用任何后端）' }]}
            value={enabled.includes(defaultBackend) ? defaultBackend : (enabled[0] || '')}
            onChange={setDefaultBackend}
          />
        </div>

        <div className="space-y-4 border border-[var(--duties-border)] p-4">
          <Toggle label="Mimo（在线 ASR + TTS）" checked={mimoOn} onChange={setMimoOn} />
          {mimoOn && (
            <>
              <div>
                <label className="mb-1 block text-xs text-[var(--duties-secondary)]">API Key</label>
                <input
                  className="w-full border border-[var(--duties-border)] bg-transparent px-3 py-2 font-mono text-sm outline-none focus:border-[var(--duties-text)]"
                  onChange={e => setM('api_key', e.target.value)}
                  placeholder={keyPresent ? `已保存：${redactedKey}，留空表示不修改` : '输入 Mimo API Key 或 ${ENV_NAME}'}
                  type="password"
                  value={mimo.api_key}
                />
                <p className="mt-1 text-xs text-[var(--duties-tertiary)]">出于安全考虑，已保存的 Key 只显示脱敏结果。</p>
              </div>
              <div className="grid gap-4 sm:grid-cols-2">
                <Field label="Base URL" value={mimo.base_url} onChange={v => setM('base_url', v)} />
                <Field label="超时秒数" value={mimo.timeout} onChange={v => setM('timeout', v)} />
                <Field label="ASR Path" value={mimo.asr_path} onChange={v => setM('asr_path', v)} />
                <Field label="ASR 模型" value={mimo.asr_model} onChange={v => setM('asr_model', v)} />
                <Field label="ASR 语言" value={mimo.asr_language} onChange={v => setM('asr_language', v)} />
                <Field label="TTS Path" value={mimo.tts_path} onChange={v => setM('tts_path', v)} />
                <Field label="TTS 模型" value={mimo.tts_model} onChange={v => setM('tts_model', v)} />
                <SelectField label="默认音色" options={MIMO_VOICES} value={mimo.tts_voice} onChange={v => setM('tts_voice', v)} />
                <Field label="TTS 格式" value={mimo.tts_format} onChange={v => setM('tts_format', v)} />
                <Field label="ffmpeg 路径（可选）" value={mimo.ffmpeg_path} onChange={v => setM('ffmpeg_path', v)} />
              </div>
            </>
          )}
        </div>

        <div className="space-y-4 border border-[var(--duties-border)] p-4">
          <Toggle label="Ryza ONNX（本地 TTS，需要模型包与 onnxruntime）" checked={ryzaOn} onChange={setRyzaOn} />
          {ryzaOn && (
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label="模型包目录（留空用默认）" value={ryza.package_dir} onChange={v => setR('package_dir', v)} />
              <SelectField label="设备" options={RYZA_DEVICES} value={ryza.device} onChange={v => setR('device', v)} />
              <SelectField label="默认音色" options={RYZA_VOICES} value={ryza.default_voice} onChange={v => setR('default_voice', v)} />
              <Field label="随机种子" value={ryza.seed} onChange={v => setR('seed', v)} />
              <Field label="空闲卸载秒数（0 = 不卸载）" value={ryza.idle_unload_sec} onChange={v => setR('idle_unload_sec', v)} />
              <Toggle label="加载时校验模型哈希" checked={ryza.validate_hashes} onChange={v => setR('validate_hashes', v)} />
            </div>
          )}
        </div>

        <div className="flex gap-2">
          <Button disabled={saving || loading} onClick={save} variant="primary">
            {saving ? '保存中...' : '保存配置'}
          </Button>
          <Button disabled={loading || saving} onClick={() => void load()} variant="ghost">
            {loading ? '读取中...' : '重新读取'}
          </Button>
        </div>
      </div>
    </section>
  );
};

function Field(props: { label: string; value: string; onChange: (value: string) => void }) {
  return (
    <label className="block">
      <span className="mb-1 block text-xs text-[var(--duties-secondary)]">{props.label}</span>
      <input
        className="w-full border border-[var(--duties-border)] bg-transparent px-3 py-2 font-mono text-sm outline-none focus:border-[var(--duties-text)]"
        onChange={e => props.onChange(e.target.value)}
        value={props.value}
      />
    </label>
  );
}

function Toggle(props: { label: string; checked: boolean; onChange: (value: boolean) => void }) {
  return (
    <label className="flex items-center gap-2 text-sm text-[var(--duties-text)]">
      <input
        checked={props.checked}
        className="accent-[var(--duties-text)]"
        onChange={e => props.onChange(e.target.checked)}
        type="checkbox"
      />
      <span>{props.label}</span>
    </label>
  );
}

function SelectField(props: {
  label: string;
  value: string;
  options: Array<{ value: string; label: string }>;
  onChange: (value: string) => void;
}) {
  return (
    <label className="block">
      <span className="mb-1 block text-xs text-[var(--duties-secondary)]">{props.label}</span>
      <select
        className="w-full border border-[var(--duties-border)] bg-[var(--duties-bg)] px-3 py-2 font-mono text-sm text-[var(--duties-text)] outline-none focus:border-[var(--duties-text)]"
        onChange={e => props.onChange(e.target.value)}
        value={props.value}
      >
        {props.options.map(option => (
          <option key={option.value} value={option.value}>{option.label}</option>
        ))}
      </select>
    </label>
  );
}

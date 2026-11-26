import { useEffect, useId, useRef, type PointerEvent } from 'react';
import { useQuery } from '@tanstack/react-query';
import { X } from 'lucide-react';
import { api, type SearchHit } from '../lib/api';
import { DoiLink } from './DoiLink';

const TRANSLATION_KEY = 'scholarflow_abstract_translations_v1';
const CACHE_LIFETIME = 30 * 24 * 60 * 60 * 1000;
type Translation = { source: string; text: string; savedAt: number };

function savedTranslations(): Translation[] {
  try {
    const entries: Translation[] = JSON.parse(localStorage.getItem(TRANSLATION_KEY) || '[]');
    return entries.filter((entry) => entry?.text && entry.savedAt > Date.now() - CACHE_LIFETIME);
  } catch {
    return [];
  }
}

function outsideDialog(event: PointerEvent<HTMLDialogElement>) {
  const { left, right, top, bottom } = event.currentTarget.getBoundingClientRect();
  return event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom;
}

export function PaperPreviewDialog({ hit, onClose }: { hit: SearchHit; onClose: () => void }) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const pressedOutside = useRef(false);
  const titleId = useId();
  const abstract = hit.abstract?.trim() || '';
  const needsTranslation = Boolean(abstract && !/[\u4e00-\u9fff]/.test(abstract));
  const translation = useQuery({
    queryKey: ['abstract-translation-zh', abstract],
    enabled: needsTranslation,
    initialData: () => needsTranslation ? savedTranslations().find((entry) => entry.source === abstract)?.text : undefined,
    staleTime: CACHE_LIFETIME,
    retry: false,
    queryFn: async () => {
      const text = (await api.translate(abstract)).translated.trim();
      if (!text) throw new Error('翻译结果为空');
      try {
        const entries = savedTranslations().filter((entry) => entry.source !== abstract);
        entries.unshift({ source: abstract, text, savedAt: Date.now() });
        localStorage.setItem(TRANSLATION_KEY, JSON.stringify(entries.slice(0, 50)));
      } catch { /* 仍可复用本次会话的查询缓存 */ }
      return text;
    },
  });

  useEffect(() => {
    const dialog = dialogRef.current;
    if (dialog && !dialog.open) dialog.showModal();
  }, []);

  return (
    <dialog ref={dialogRef} {...({ closedby: 'any' } as Record<string, string>)}
      aria-labelledby={titleId} onClose={onClose}
      onPointerDown={(event) => {
        pressedOutside.current = !('closedBy' in event.currentTarget) && outsideDialog(event);
      }}
      onPointerUp={(event) => {
        if (pressedOutside.current && outsideDialog(event)) event.currentTarget.close();
        pressedOutside.current = false;
      }}
      className="paper-preview-dialog fixed inset-0 m-auto max-h-[85dvh] w-[calc(100%-2rem)] max-w-2xl overflow-y-auto rounded-2xl border border-gray-100 bg-white text-gray-900 shadow-xl">
      <header className="sticky top-0 flex items-center justify-between border-b border-gray-100 bg-white px-6 py-4">
        <h1 id={titleId} className="text-sm font-semibold">文献详情</h1>
        <form method="dialog">
          <button aria-label="关闭文献详情" className="rounded-lg p-1.5 text-gray-600 hover:bg-gray-100">
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </form>
      </header>
      <div className="space-y-4 px-6 py-4">
        <h2 className="text-base font-semibold leading-snug">{hit.title}</h2>
        <div className="grid grid-cols-2 gap-3 text-xs text-gray-700">
          {hit.authors?.length ? <div className="col-span-2">作者：{hit.authors.join('、')}</div> : null}
          {hit.year && <div>年份：{hit.year}</div>}
          <div>期刊：{hit.journal?.trim() || '未提供'}</div>
          {hit.doi && <div className="col-span-2">DOI：<DoiLink doi={hit.doi} /></div>}
          <div>来源：{hit.source}</div>
          {hit.is_open_access === 1 && <div>开放获取</div>}
        </div>
        {abstract && (
          <div>
            <h3 className="mb-2 text-xs font-medium text-gray-600">摘要（原文）</h3>
            <p className="text-sm leading-relaxed text-gray-700">{abstract}</p>
          </div>
        )}
        {needsTranslation && (
          <div>
            <h3 className="mb-2 text-xs font-medium text-gray-600">中文翻译</h3>
            {translation.data ? <p className="whitespace-pre-line text-sm leading-relaxed text-gray-700">{translation.data}</p>
              : translation.isError ? (
                <div className="flex items-center gap-2 text-sm text-red-700">
                  <span role="status">翻译失败</span>
                  <button type="button" onClick={() => void translation.refetch()} className="rounded px-2 py-1 underline">重试</button>
                </div>
              ) : <p className="text-sm text-gray-600">翻译中…</p>}
          </div>
        )}
      </div>
    </dialog>
  );
}

import { keepPreviousData, useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { api, type PaperResponse, type StatsResponse } from '../lib/api';

/**
 * 文献库数据 hook。
 * 使用 TanStack Query 缓存 papers 和 stats。
 */
export const LIBRARY_PAGE_SIZE = 50;

export function useRefreshLibrary() {
  const queryClient = useQueryClient();
  return () => Promise.all([
    queryClient.invalidateQueries({ queryKey: ['papers'] }),
    queryClient.invalidateQueries({ queryKey: ['stats'] }),
  ]);
}

export function usePapers(page: number) {
  const refresh = useRefreshLibrary();

  const stats = useQuery<StatsResponse>({
    queryKey: ['stats'],
    queryFn: api.stats,
    staleTime: 30_000,
    refetchInterval: (query) => query.state.data?.processing_count ? 2000 : false,
  });

  const papers = useQuery<PaperResponse>({
    queryKey: ['papers', page],
    queryFn: () => api.papers(LIBRARY_PAGE_SIZE, (page - 1) * LIBRARY_PAGE_SIZE),
    placeholderData: keepPreviousData,
    staleTime: 30_000,
    refetchInterval: (query) => stats.data?.processing_count || query.state.data?.papers.some((p) => p.is_processing) ? 2000 : false,
  });

  const deletePaper = useMutation({
    mutationFn: (paperId: number) => api.deletePaper(paperId),
    onSuccess: refresh,
  });

  return { papers, stats, deletePaper, refresh };
}

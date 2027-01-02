// 首頁視圖：無標籤／AI 待審核極速整理入口、穩定排序標籤封面牆、標籤快捷動作

import { api, escapeHtml } from '../api.js';
import { dom } from '../core/dom.js';
import { closeModal, confirmDanger, openModal } from '../core/modal_manager.js';
import {
  applyTagsPayload,
  events,
  findTagById,
  getUntaggedFallback,
  state,
  tagsSignature,
} from '../core/store.js';
import {
  invalidateThumbUrl,
  observeThumbImages,
  resetViewMediaPipeline,
} from '../core/thumb_cache.js';
import { attachHold3s } from '../ui/hold_gesture.js';
import { icon, ICONS } from '../ui/icons.js';
import { toast } from '../ui/toast.js';
import { openCollectionEditorModal } from './collections_sheet.js';

export function createHomeView({
  renderTopbar,
  renderBottomBar,
  renderClipboard,
  checkClipboard,
  openGallery,
  openAddSheet,
  openCoverForTag,
  openTagStudio,
  startTriageForQuery,
}) {
  async function loadHome({ restoreScroll = false } = {}) {
    state.view = 'home';
    state.selectMode = false;
    state.selectedIds.clear();
    renderTopbar();
    renderBottomBar();
    renderClipboard();
    checkClipboard();

    const renderedFromCache = state.hasLoadedHome;
    const prevSig = renderedFromCache
      ? tagsSignature(state.untagged, state.totalCount, state.tags, state.aiPendingReviewCount, state.collections)
      : '';

    if (renderedFromCache) {
      renderHome();
      if (restoreScroll) window.scrollTo(0, state.homeScrollY || 0);
    }

    try {
      const data = await api.listTags();
      applyTagsPayload(data);
      if (state.view !== 'home') return;
      renderTopbar();
      const nextSig = tagsSignature(state.untagged, state.totalCount, state.tags, state.aiPendingReviewCount, state.collections);
      if (!renderedFromCache || nextSig !== prevSig) {
        renderHome();
      }
    } catch (err) {
      if (err.status !== 401 && !renderedFromCache) {
        toast(err.detail || '無法載入標籤列表', true);
      }
    }
  }

  function renderHome() {
    const gen = resetViewMediaPipeline();
    const untagged = getUntaggedFallback();
    const hasUntaggedItems = (untagged.count || 0) > 0;
    const aiPending = state.aiPendingReviewCount || 0;

    const quickRowHtml = `
      <div class="home-summary-bar">
        <div class="home-quick-row">
          <button type="button" class="inbox-strip ${hasUntaggedItems ? '' : 'is-empty'}" id="untagged-card">
            <div class="inbox-thumb">
              ${untagged.cover_url
                ? `<img data-private="1" data-src="${escapeHtml(untagged.cover_url)}" alt="" decoding="async" style="object-position:${untagged.focal_x}% ${untagged.focal_y}%">`
                : `<span style="width:22px;height:22px;display:inline-flex">${ICONS.inbox}</span>`
              }
            </div>
            <div class="inbox-meta">
              <div class="inbox-title">
                <span>未加標籤</span>
                <span class="inbox-pill">${untagged.count || 0}</span>
              </div>
            </div>
            <span class="inbox-arrow" style="width:20px;height:20px;display:inline-flex">${ICONS.chevronRight}</span>
          </button>
          <button type="button" class="all-media-pill" id="all-media-btn" aria-label="瀏覽全部圖影">
            <span class="all-media-icon" aria-hidden="true">${icon('image', 'is-lg')}</span>
            <span class="all-media-meta">
              <span class="all-media-label">全部</span>
              <span class="all-media-count">${state.totalCount}</span>
            </span>
            <span class="all-media-arrow" aria-hidden="true">${ICONS.chevronRight}</span>
          </button>
        </div>
        ${aiPending > 0 ? `
          <div class="ai-review-banner" id="home-ai-review-banner">
            <button type="button" class="ai-review-main" id="home-ai-review-open">
              <span class="ai-review-icon">${icon('ai', 'is-lg')}</span>
              <div class="ai-review-meta">
                <div class="ai-review-title">AI 待審核 <span class="inbox-pill is-ai">${aiPending}</span></div>
              </div>
            </button>
            <button type="button" class="btn btn-primary btn-sm ai-review-triage-btn" id="home-ai-triage-btn">
              ${ICONS.bolt}<span>極速整理</span>
            </button>
          </div>
        ` : ''}
      </div>
    `;

    const collections = state.collections || [];
    let gridHtml = '';
    if (state.tags.length === 0 && collections.length === 0) {
      gridHtml = `
        <div class="empty-state">
          <div class="empty-state-icon">${ICONS.tag}</div>
          <h3>尚未建立標籤</h3>
          <div class="empty-actions">
            <button type="button" class="btn btn-primary" id="empty-new-tag">新增標籤</button>
            <button type="button" class="btn btn-secondary" id="empty-add-url">貼上連結</button>
          </div>
        </div>
      `;
    } else {
      const colCardsHtml = collections.map((col) => {
        const fx = Number.isFinite(Number(col.focal_x)) ? Number(col.focal_x) : 50;
        const fy = Number.isFinite(Number(col.focal_y)) ? Number(col.focal_y) : 50;
        return `
          <article class="cat-card is-collection" data-col-id="${escapeHtml(col.id)}" tabindex="0" role="button" aria-label="開啟集合 ${escapeHtml(col.name)}（${col.count || 0} 項）">
            ${col.cover_url
              ? `<img class="cat-cover" data-private="1" data-src="${escapeHtml(col.cover_url)}" alt="" decoding="async" style="object-position:${fx}% ${fy}%">`
              : `<div class="cat-placeholder"><span style="width:28px;height:28px;display:inline-flex">${ICONS.layers}</span></div>`
            }
            <div class="cat-scrim">
              <div class="cat-name"><span class="cat-col-ico">${icon('layers', 'is-xs')}</span>${escapeHtml(col.name)}</div>
              <div class="cat-count">
                <span>${col.count || 0} 張</span>
                <span class="cat-ai-badge is-col">${col.sort_mode === 'hot' ? icon('flame', 'is-xs') : ''}<span>集合</span></span>
              </div>
            </div>
            <button type="button" class="cat-menu-btn" data-col-menu="${escapeHtml(col.id)}" aria-label="集合操作">${ICONS.more}</button>
            <div class="hold-hint-pill" aria-hidden="true">繼續按住編輯集合</div>
            <div class="hold-progress-bar" aria-hidden="true"></div>
          </article>
        `;
      }).join('');

      const tagCardsHtml = state.tags.map((tag) => `
        <article class="cat-card" data-tag-id="${escapeHtml(tag.id)}" tabindex="0" role="button" aria-label="開啟標籤 ${escapeHtml(tag.name)}（${tag.count} 張）">
          ${tag.cover_url
            ? `<img class="cat-cover" data-private="1" data-src="${escapeHtml(tag.cover_url)}" alt="" decoding="async" style="object-position:${tag.focal_x}% ${tag.focal_y}%">`
            : `<div class="cat-placeholder"><span style="width:28px;height:28px;display:inline-flex">${ICONS.tag}</span></div>`
          }
          <div class="cat-scrim">
            <div class="cat-name">${tag.pinned ? `<span class="cat-pin-star">${icon('starFilled', 'is-xs')}</span>` : ''}${escapeHtml(tag.name)}</div>
            <div class="cat-count">
              <span>${tag.count} 張</span>
              ${tag.ai_skip_media ? `<span class="cat-ai-badge is-skip">不用 AI</span>` : ''}
              ${tag.ai_count > 0 ? `<span class="cat-ai-badge is-pending">${icon('ai', 'is-xs')}<span>${tag.ai_count}</span></span>` : ''}
              ${!tag.ai_skip_media && tag.has_prompt ? `<span class="cat-ai-badge">規則</span>` : ''}
            </div>
          </div>
          <button type="button" class="cat-menu-btn" data-tag-menu="${escapeHtml(tag.id)}" aria-label="標籤操作">${ICONS.more}</button>
          <div class="hold-hint-pill" aria-hidden="true">繼續按住開啟規則</div>
          <div class="hold-progress-bar" aria-hidden="true"></div>
        </article>
      `).join('');

      gridHtml = `<section class="category-grid">${colCardsHtml}${tagCardsHtml}</section>`;
    }

    dom.content.innerHTML = quickRowHtml + gridHtml;
    observeThumbImages(dom.content, gen);

    const untaggedBtn = dom.content.querySelector('#untagged-card');
    if (untaggedBtn) {
      let pressTimer = null;
      let longPressed = false;
      untaggedBtn.addEventListener('pointerdown', () => {
        longPressed = false;
        pressTimer = setTimeout(() => {
          longPressed = true;
          openCoverForTag(getUntaggedFallback());
        }, 520);
      });
      const cancelPress = () => { if (pressTimer) { clearTimeout(pressTimer); pressTimer = null; } };
      untaggedBtn.addEventListener('pointerup', cancelPress);
      untaggedBtn.addEventListener('pointercancel', cancelPress);
      untaggedBtn.addEventListener('pointermove', cancelPress);
      untaggedBtn.addEventListener('click', () => {
        if (longPressed) { longPressed = false; return; }
        openGallery({ untagged: true, tagIds: [], aiFilter: 'all' });
      });
    }

    dom.content.querySelector('#all-media-btn')?.addEventListener('click', () => {
      openGallery({ untagged: false, tagIds: [], aiFilter: 'all' });
    });
    dom.content.querySelector('#home-ai-review-open')?.addEventListener('click', () => {
      openGallery({ untagged: false, tagIds: [], aiFilter: 'ai_pending', sort: 'ai_low_conf' });
    });
    dom.content.querySelector('#home-ai-triage-btn')?.addEventListener('click', () => {
      startTriageForQuery({ untagged: false, tagIds: [], aiFilter: 'ai_pending', sort: 'ai_low_conf', label: 'AI 待審核整理' });
    });
    dom.content.querySelector('#empty-new-tag')?.addEventListener('click', () => openAddSheet({ initialTab: 'tag' }));
    dom.content.querySelector('#empty-add-url')?.addEventListener('click', () => openAddSheet({ initialTab: 'url' }));

    dom.content.querySelectorAll('.cat-card[data-col-id]').forEach((card) => {
      const colId = card.dataset.colId;
      const getCol = () => (state.collections || []).find((c) => c.id === colId);
      const consumeHold = attachHold3s(
        card,
        () => {
          const col = getCol();
          if (!col) return;
          openCollectionEditorModal({
            collection: col,
            onSaved: async () => {
              events.emit('tags:changed', { silent: true });
              await loadHome({ restoreScroll: true });
            },
          });
        },
        { ignoreSelector: '.cat-menu-btn' },
      );
      const openCol = () => {
        const col = getCol();
        if (!col) return;
        openGallery({
          untagged: false,
          tagIds: col.tag_ids || [],
          excludeTags: col.exclude_tag_ids || [],
          match: col.match_mode || 'all',
          sort: col.sort_mode || 'newest',
          typeFilter: col.type_filter || 'all',
          collectionName: col.name,
        });
      };
      card.addEventListener('click', (e) => {
        if (e.target.closest('.cat-menu-btn')) return;
        if (consumeHold()) return;
        openCol();
      });
      card.addEventListener('keydown', (e) => {
        if (e.target.closest('.cat-menu-btn')) return;
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          openCol();
        }
      });
      card.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        const col = getCol();
        if (col) openCollectionActionsSheet(col);
      });
    });

    dom.content.querySelectorAll('[data-col-menu]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const col = (state.collections || []).find((c) => c.id === btn.dataset.colMenu);
        if (col) openCollectionActionsSheet(col);
      });
    });

    dom.content.querySelectorAll('.cat-card[data-tag-id]').forEach((card) => {
      const tagId = card.dataset.tagId;
      const consumeHold = attachHold3s(
        card,
        () => openTagStudio({ initialTagId: tagId }),
        { ignoreSelector: '.cat-menu-btn' },
      );
      const openTag = () => {
        openGallery({ untagged: false, tagIds: [tagId], match: 'all', aiFilter: 'all' });
      };
      card.addEventListener('click', (e) => {
        if (e.target.closest('.cat-menu-btn')) return;
        if (consumeHold()) return;
        openTag();
      });
      card.addEventListener('keydown', (e) => {
        if (e.target.closest('.cat-menu-btn')) return;
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          openTag();
        }
      });
      card.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        const tag = findTagById(tagId);
        if (tag) openTagActionsSheet(tag);
      });
    });

    dom.content.querySelectorAll('[data-tag-menu]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const tag = findTagById(btn.dataset.tagMenu);
        if (tag) openTagActionsSheet(tag);
      });
    });
  }

  function openCollectionActionsSheet(col) {
    openModal('collection-actions', `
      <div class="sheet">
        <div class="sheet-header">
          <h2 class="sheet-title">${escapeHtml(col.name)}</h2>
          <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
        </div>
        <div class="sheet-body">
          <div class="action-list">
            <button type="button" class="action-item" id="ca-edit">
              <span>編輯集合條件與名稱</span>
              <span style="width:18px;height:18px;display:inline-flex;color:var(--text-dim)">${ICONS.chevronRight}</span>
            </button>
            <button type="button" class="action-item" id="ca-cover">
              <span>自訂封面與構圖</span>
              <span style="width:18px;height:18px;display:inline-flex;color:var(--text-dim)">${ICONS.chevronRight}</span>
            </button>
          </div>
          <div class="action-danger-zone">
            <button type="button" class="btn btn-danger-mini" id="ca-delete">刪除集合</button>
          </div>
        </div>
      </div>
    `);

    dom.modalRoot.querySelector('#ca-edit')?.addEventListener('click', () => {
      closeModal();
      openCollectionEditorModal({
        collection: col,
        onSaved: async () => {
          events.emit('tags:changed', { silent: true });
          await loadHome({ restoreScroll: true });
        },
      });
    });
    dom.modalRoot.querySelector('#ca-cover')?.addEventListener('click', () => {
      closeModal();
      openCoverForTag({ ...col, is_collection: true });
    });
    dom.modalRoot.querySelector('#ca-delete')?.addEventListener('click', async () => {
      const ok = await confirmDanger({
        title: `刪除集合「${col.name}」？`,
        message: '僅移除快捷集合。',
        confirmText: '刪除集合',
      });
      if (!ok) return;
      try {
        await api.deleteCollection(col.id);
        if (col.cover_url) invalidateThumbUrl(col.cover_url);
        closeModal();
        toast(`已移除集合「${col.name}」`);
        events.emit('tags:changed', { silent: false });
        await loadHome();
      } catch (err) {
        toast(err.detail || '刪除失敗', true);
      }
    });
  }

  function openTagActionsSheet(tag) {
    openModal('tag-actions', `
      <div class="sheet">
        <div class="sheet-header">
          <h2 class="sheet-title">${escapeHtml(tag.name)}</h2>
          <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
        </div>
        <div class="sheet-body">
          <div class="action-list">
            <button type="button" class="action-item" id="ta-studio">
              <span>規則設定・釘選・合併・AI 清理</span>
              <span style="width:18px;height:18px;display:inline-flex;color:var(--text-dim)">${ICONS.chevronRight}</span>
            </button>
            ${tag.ai_count > 0 ? `
              <button type="button" class="action-item" id="ta-triage-ai">
                <span class="ico-row">${icon('search', 'is-md')}<span>極速檢查本標籤 ${tag.ai_count} 筆 AI 貼標</span></span>
                <span style="width:18px;height:18px;display:inline-flex;color:var(--text-dim)">${ICONS.chevronRight}</span>
              </button>
            ` : ''}
            <button type="button" class="action-item" id="ta-cover">
              <span>自訂封面與構圖</span>
              <span style="width:18px;height:18px;display:inline-flex;color:var(--text-dim)">${ICONS.chevronRight}</span>
            </button>
            <button type="button" class="action-item" id="ta-rename">
              <span>重新命名標籤</span>
              <span style="width:18px;height:18px;display:inline-flex;color:var(--text-dim)">${ICONS.chevronRight}</span>
            </button>
          </div>
          <div class="action-danger-zone">
            <button type="button" class="btn btn-danger-mini" id="ta-delete">刪除標籤</button>
          </div>
        </div>
      </div>
    `);

    dom.modalRoot.querySelector('#ta-studio')?.addEventListener('click', () => {
      closeModal();
      openTagStudio({ initialTagId: tag.id });
    });
    dom.modalRoot.querySelector('#ta-triage-ai')?.addEventListener('click', () => {
      closeModal();
      startTriageForQuery({
        untagged: false,
        tagIds: [tag.id],
        aiFilter: 'ai_pending_in_tag',
        sort: 'ai_low_conf',
        label: `檢查 AI 標籤：${tag.name}`,
      });
    });
    dom.modalRoot.querySelector('#ta-cover')?.addEventListener('click', () => {
      closeModal();
      openCoverForTag(tag);
    });
    dom.modalRoot.querySelector('#ta-rename')?.addEventListener('click', () => {
      openModal('tag-rename', `
        <div class="sheet">
          <div class="sheet-header">
            <h2 class="sheet-title">重新命名標籤</h2>
            <button type="button" class="icon-btn" data-close-modal aria-label="關閉">${ICONS.close}</button>
          </div>
          <form id="rename-form" class="sheet-body">
            <div class="field">
              <label class="field-label" for="rename-input">新標籤名稱</label>
              <input id="rename-input" class="input" type="text" maxlength="60" required value="${escapeHtml(tag.name)}">
            </div>
            <button type="submit" class="btn btn-primary btn-block">儲存名稱</button>
          </form>
        </div>
      `);
      const input = dom.modalRoot.querySelector('#rename-input');
      input.focus();
      input.select();
      dom.modalRoot.querySelector('#rename-form').addEventListener('submit', async (e) => {
        e.preventDefault();
        const nextName = input.value.trim();
        if (!nextName) return;
        try {
          await api.renameTag(tag.id, nextName);
          closeModal();
          toast('已更新標籤名稱');
          await loadHome();
        } catch (err) {
          toast(err.detail || '重新命名失敗', true);
        }
      });
    });
    dom.modalRoot.querySelector('#ta-delete')?.addEventListener('click', async () => {
      const ok = await confirmDanger({
        title: `刪除標籤「${tag.name}」？`,
        message: '僅移除標籤與關聯。',
        confirmText: '刪除標籤',
      });
      if (!ok) return;
      try {
        await api.deleteTag(tag.id);
        if (tag.cover_url) invalidateThumbUrl(tag.cover_url);
        closeModal();
        toast(`已移除標籤「${tag.name}」`);
        events.emit('tags:changed', { silent: false });
        await loadHome();
      } catch (err) {
        toast(err.detail || '刪除失敗', true);
      }
    });
  }

  return { loadHome, renderHome };
}

/**
 * CookMate Admin Shell Controller (V2 - Seamless SPA Shell)
 * 1. Lỗi A: Xóa hoàn toàn 2 thanh preview dư thừa, website User hiển thị trực tiếp từ Header User
 * 2. Lỗi B: Nút điều khiển duy nhất (#sidebarToggleBtn) đóng/mở sidebar:
 *    - Khi mở: hiển thị dấu X (fa-solid fa-xmark)
 *    - Khi đóng: hiển thị 3 gạch (fa-solid fa-bars), sidebar ẩn gọn (width: 0), nội dung mở rộng full
 * 3. Lỗi C: Điều hướng Admin không reload toàn bộ trang, duy trì trạng thái Sidebar ổn định 100%
 */

(function () {
  'use strict';

  // Chống nhúng trang Admin bên trong chính iframe xem trước
  if (window.self !== window.top && window.location.pathname.indexOf('/admin/') !== -1) {
    try {
      window.top.location.href = window.location.href;
      return;
    } catch (e) {}
  }

  // Khôi phục trạng thái sớm từ sessionStorage ngay trên <html>
  var isSavedClosed = sessionStorage.getItem('cookmate_sidebar_closed') === 'true' ||
                      sessionStorage.getItem('cookmate_sidebar_collapsed') === 'true';
  if (isSavedClosed && window.innerWidth >= 1024) {
    document.documentElement.classList.add('sidebar-is-closed');
  }

  var ADMIN_PAGES = [
    'index.html',
    'statistics.html',
    'approve-recipes.html',
    'review-recipe.html',
    'recipe-form.html',
    'recipes.html',
    'categories.html',
    'ingredients.html',
    'translations.html',
    'accounts.html',
    'comments.html'
  ];

  var AdminShell = {
    _navSeq: 0,
    _abortController: null,
    _pageCleanups: [],
    _pageTimers: [],
    _iframeObserver: null,
    _resizeTimer: null,
    _lastIsDesktop: window.innerWidth >= 1024,
    _eventsBound: false,

    init: function () {
      // 1. Kiểm tra xác thực quyền Admin trước khi khởi tạo shell
      if (typeof window.checkAdminAuth === 'function') {
        if (!window.checkAdminAuth()) return;
      } else if (typeof CookMateStorage !== 'undefined') {
        if (!CookMateStorage.isAdminSessionValid()) {
          window.location.replace('../auth/login.html');
          return;
        }
      }

      this.cacheDom();
      this.setupSingleToggleButton();
      this.setupSidebarPosition();
      this.bindEvents();
      this.restoreSidebarState();
      this.checkUrlParams();
      this.syncToggleButtonPlacement();
    },

    cacheDom: function () {
      this.layout = document.querySelector('.admin-layout');
      this.sidebar = document.getElementById('adminSidebar');
      this.backdrop = document.getElementById('sidebarBackdrop');
      this.toggleBtn = document.getElementById('sidebarToggleBtn');
      this.adminMain = document.querySelector('.admin-main');
      this.adminHeader = document.querySelector('.admin-header');
      this.mainContent = document.querySelector('.admin-content');
      this.headerTitle = document.querySelector('.admin-header__title');
    },

    /**
     * Thiết lập nút Toggle duy nhất điều khiển Sidebar và loại bỏ nút trùng lặp
     */
    setupSingleToggleButton: function () {
      if (!this.sidebar) return;

      var header = this.sidebar.querySelector('.admin-sidebar__header');
      if (!header) return;

      var toggleBtn = document.getElementById('sidebarToggleBtn');
      if (!toggleBtn) {
        toggleBtn = document.createElement('button');
        toggleBtn.id = 'sidebarToggleBtn';
        toggleBtn.className = 'admin-sidebar-toggle-btn';
        toggleBtn.setAttribute('aria-label', 'Đóng menu sidebar');
        toggleBtn.setAttribute('aria-expanded', 'true');
        toggleBtn.setAttribute('title', 'Đóng menu sidebar');
        toggleBtn.innerHTML = '<i class="fa-solid fa-xmark"></i>';
        header.appendChild(toggleBtn);
      }

      // Xóa bỏ nút close cũ nếu còn sót lại để không có 2 nút
      var oldClose = document.getElementById('sidebarCloseBtn');
      if (oldClose && oldClose !== toggleBtn) {
        oldClose.remove();
      }

      // Xóa bỏ nút toggle thừa trên admin-header nếu có
      var headerToggles = document.querySelectorAll('.admin-header__toggle');
      headerToggles.forEach(function (btn) {
        if (btn !== toggleBtn) btn.remove();
      });

      this.toggleBtn = toggleBtn;
      this.syncToggleButtonPlacement();
    },

    /**
     * Đồng bộ vị trí DOM, class và icon của nút #sidebarToggleBtn một cách idempotent
     */
    syncToggleButtonPlacement: function () {
      if (!this.toggleBtn) {
        this.toggleBtn = document.getElementById('sidebarToggleBtn');
      }
      if (!this.toggleBtn) return;

      if (!this.layout) this.layout = document.querySelector('.admin-layout');
      if (!this.sidebar) this.sidebar = document.getElementById('adminSidebar');
      this.adminHeader = document.querySelector('.admin-header');

      var isOpen = this.isSidebarOpen();
      var isViewingWebsite = !!(this.layout && this.layout.classList.contains('viewing-website'));

      if (isOpen) {
        var sidebarHeader = this.sidebar ? this.sidebar.querySelector('.admin-sidebar__header') : null;
        this.toggleBtn.className = 'admin-sidebar-toggle-btn';
        this.toggleBtn.style.left = '';
        this.toggleBtn.style.top = '';
        if (sidebarHeader && this.toggleBtn.parentElement !== sidebarHeader) {
          sidebarHeader.appendChild(this.toggleBtn);
        }
        this.updateButtonUI(true);
        this.syncWebsiteIframeOverlayState();
      } else if (isViewingWebsite || !this.adminHeader) {
        this.toggleBtn.className = 'admin-sidebar-toggle-btn admin-sidebar-toggle-btn--bars admin-sidebar-toggle-btn--floating';
        if (this.toggleBtn.parentElement !== document.body) {
          document.body.appendChild(this.toggleBtn);
        }
        this.updateButtonUI(false);
        this.syncWebsiteIframeOverlayState();
      } else {
        this.toggleBtn.className = 'admin-sidebar-toggle-btn admin-sidebar-toggle-btn--bars';
        this.toggleBtn.style.left = '';
        this.toggleBtn.style.top = '';
        if (this.toggleBtn.parentElement !== this.adminHeader || this.adminHeader.firstElementChild !== this.toggleBtn) {
          if (this.adminHeader.firstChild) {
            this.adminHeader.insertBefore(this.toggleBtn, this.adminHeader.firstChild);
          } else {
            this.adminHeader.appendChild(this.toggleBtn);
          }
        }
        this.updateButtonUI(false);
        this.syncWebsiteIframeOverlayState();
      }
    },

    /**
     * Đảm bảo nút "Xem website CookMate" ở đầu Sidebar
     */
    setupSidebarPosition: function () {
      if (!this.sidebar) return;

      var nav = this.sidebar.querySelector('.admin-sidebar__nav');
      if (!nav) return;

      var existingTopBtn = document.getElementById('btnViewWebsite');
      if (!existingTopBtn) {
        var topWrap = document.createElement('div');
        topWrap.className = 'admin-sidebar__top-action';
        topWrap.innerHTML = '' +
          '<a href="../../index.html" class="admin-sidebar__link admin-sidebar__link--website" id="btnViewWebsite" data-tooltip="Xem website CookMate" title="Xem website CookMate">' +
            '<i class="fa-solid fa-globe"></i>' +
            '<span>Xem website CookMate</span>' +
          '</a>' +
          '<div class="admin-sidebar__divider"></div>';

        if (nav.firstChild) {
          nav.insertBefore(topWrap, nav.firstChild);
        } else {
          nav.appendChild(topWrap);
        }
      }

      // Xóa mọi bản sao cũ ở cuối sidebar
      var allLinks = nav.querySelectorAll('.admin-sidebar__link');
      allLinks.forEach(function (link) {
        if (link.id !== 'btnViewWebsite') {
          var text = link.textContent.trim().toLowerCase();
          if (text.indexOf('xem website') !== -1) {
            link.remove();
          }
        }
      });
    },

    resolveAdminTarget: function (href, linkEl) {
      if (!href) return null;
      if (linkEl && (linkEl.getAttribute('target') === '_blank' || linkEl.hasAttribute('download'))) {
        return null;
      }
      var trimmed = href.trim();
      if (!trimmed || trimmed.charAt(0) === '#' ||
          trimmed.indexOf('javascript:') === 0 ||
          trimmed.indexOf('mailto:') === 0 ||
          trimmed.indexOf('tel:') === 0) {
        return null;
      }

      try {
        var resolved = new URL(trimmed, window.location.href);
        if (resolved.origin !== window.location.origin) return null;

        var pathname = resolved.pathname.replace(/\\/g, '/');
        var adminMatch = pathname.match(/\/pages\/admin\/([^/]+)$/);
        if (!adminMatch) return null;

        var fileName = adminMatch[1];
        if (ADMIN_PAGES.indexOf(fileName) === -1) return null;

        return fileName + (resolved.search || '');
      } catch (e) {
        return null;
      }
    },

    isWebsiteToggleLink: function (href, linkEl) {
      if (linkEl && linkEl.id === 'btnViewWebsite') return true;
      if (!href) return false;
      try {
        var resolved = new URL(href, window.location.href);
        if (resolved.origin !== window.location.origin) return false;
        var pathname = resolved.pathname.replace(/\\/g, '/');
        return pathname === '/index.html' || pathname === '/';
      } catch (e) {
        return false;
      }
    },

    bindEvents: function () {
      if (this._eventsBound) return;
      this._eventsBound = true;
      var self = this;

      // Bắt sự kiện click nút Toggle duy nhất
      if (this.toggleBtn && !this.toggleBtn.dataset.shellBound) {
        this.toggleBtn.dataset.shellBound = '1';
        this.toggleBtn.addEventListener('click', function (e) {
          e.preventDefault();
          e.stopPropagation();
          self.toggleSidebar();
        });
      }

      // Click vào backdrop trên mobile để đóng
      if (this.backdrop) {
        this.backdrop.addEventListener('click', function (e) {
          e.preventDefault();
          self.closeSidebar();
        });
      }

      // Lưu vị trí cuộn sidebar khi cuộn
      if (this.sidebar) {
        this.sidebar.addEventListener('scroll', function () {
          sessionStorage.setItem('cookmate_sidebar_scroll', self.sidebar.scrollTop);
        }, { passive: true });
      }

      // LẮNG NGHE ĐIỀU HƯỚNG SPA KHÔNG RELOAD TRÊN CÁC LIÊN KẾT ADMIN (Delegated duy nhất)
      document.addEventListener('click', function (e) {
        if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button !== 0) return;
        var link = e.target && e.target.closest ? e.target.closest('a') : null;
        if (!link) return;

        var href = link.getAttribute('href');
        if (!href) return;

        // Bỏ qua external, javascript, hash
        if (/^(https?:|\/\/|javascript:|mailto:|tel:|#)/i.test(href.trim())) {
          return;
        }

        // Nếu là nút Xem website CookMate
        if (self.isWebsiteToggleLink(href, link)) {
          e.preventDefault();
          self.toggleWebsitePreview(true);
          return;
        }

        // Kiểm tra xem link có trỏ tới trang admin nội bộ không
        var targetRelUrl = self.resolveAdminTarget(href, link);
        if (targetRelUrl) {
          e.preventDefault();
          // Nếu đang xem website, đóng preview trước khi nạp trang mới (không pushState kép)
          if (self.layout && self.layout.classList.contains('viewing-website')) {
            self.toggleWebsitePreview(false, { pushHistory: false });
          }
          // Đóng drawer trên mobile nếu đang mở
          if (window.innerWidth < 1024) {
            self.closeSidebar();
          }
          // Điều hướng in-place không reload
          self.loadPageContent(targetRelUrl, { pushToHistory: true });
        }
      });

      // Lắng nghe nút Back / Forward của trình duyệt (KHÔNG gọi history.pushState trong popstate)
      window.addEventListener('popstate', function () {
        var urlParams = new URLSearchParams(window.location.search);
        if (urlParams.get('view') === 'website') {
          self.toggleWebsitePreview(true, { pushHistory: false });
        } else {
          if (self.layout && self.layout.classList.contains('viewing-website')) {
            self.toggleWebsitePreview(false, { pushHistory: false });
          }
          var path = window.location.pathname.split('/').pop() || 'index.html';
          var relUrl = path + (window.location.search || '');
          self.loadPageContent(relUrl, { pushToHistory: false });
        }
      });

      // Đồng bộ trạng thái sidebar & nút toggle khi đổi kích thước viewport qua mốc 1024px
      window.addEventListener('resize', function () {
        if (self._resizeTimer) {
          clearTimeout(self._resizeTimer);
        }
        self._resizeTimer = setTimeout(function () {
          self._resizeTimer = null;
          self.handleViewportResize();
        }, 60);
      });
    },

    handleViewportResize: function () {
      var isDesktop = window.innerWidth >= 1024;
      if (isDesktop !== this._lastIsDesktop) {
        this._lastIsDesktop = isDesktop;
        if (isDesktop) {
          // Chuyển từ mobile/tablet lên desktop: xóa trạng thái drawer mobile, khôi phục trạng thái desktop
          if (this.sidebar) this.sidebar.classList.remove('active');
          if (this.backdrop) this.backdrop.classList.remove('active');
          var isClosed = sessionStorage.getItem('cookmate_sidebar_closed') === 'true' ||
                         sessionStorage.getItem('cookmate_sidebar_collapsed') === 'true';
          if (isClosed) {
            if (this.layout) this.layout.classList.add('sidebar-closed');
            document.documentElement.classList.add('sidebar-is-closed');
          } else {
            if (this.layout) this.layout.classList.remove('sidebar-closed');
            document.documentElement.classList.remove('sidebar-is-closed');
          }
          if (!document.getElementById('mandatoryPasswordChangeOverlay')) {
            document.body.style.overflow = '';
          }
        } else {
          // Chuyển từ desktop xuống mobile/tablet: mặc định đóng drawer mobile
          if (this.sidebar) this.sidebar.classList.remove('active');
          if (this.backdrop) this.backdrop.classList.remove('active');
        }
      }
      this.syncToggleButtonPlacement();
      this.syncWebsiteIframeOverlayState();
    },

    /**
     * Bật / Tắt Sidebar và cập nhật icon (3 gạch <-> X)
     */
    toggleSidebar: function () {
      if (this.isSidebarOpen()) {
        this.closeSidebar();
      } else {
        this.openSidebar();
      }
    },

    isSidebarOpen: function () {
      if (window.innerWidth >= 1024) {
        if (this.layout && this.layout.classList.contains('sidebar-closed')) return false;
        if (document.documentElement.classList.contains('sidebar-is-closed')) return false;
        return true;
      }
      return this.sidebar ? this.sidebar.classList.contains('active') : false;
    },

    openSidebar: function () {
      if (window.innerWidth >= 1024) {
        if (this.layout) this.layout.classList.remove('sidebar-closed');
        document.documentElement.classList.remove('sidebar-is-closed');
        sessionStorage.setItem('cookmate_sidebar_closed', 'false');
      } else {
        if (this.sidebar) this.sidebar.classList.add('active');
        if (this.backdrop) this.backdrop.classList.add('active');
      }

      this.syncToggleButtonPlacement();
    },

    closeSidebar: function () {
      if (window.innerWidth >= 1024) {
        if (this.layout) this.layout.classList.add('sidebar-closed');
        document.documentElement.classList.add('sidebar-is-closed');
        sessionStorage.setItem('cookmate_sidebar_closed', 'true');
      } else {
        if (this.sidebar) this.sidebar.classList.remove('active');
        if (this.backdrop) this.backdrop.classList.remove('active');
      }

      this.syncToggleButtonPlacement();
    },

    updateButtonUI: function (isOpen) {
      if (!this.toggleBtn) return;

      if (isOpen) {
        if (!this.toggleBtn.querySelector('.fa-xmark')) {
          this.toggleBtn.innerHTML = '<i class="fa-solid fa-xmark"></i>';
        }
        this.toggleBtn.setAttribute('aria-label', 'Đóng menu sidebar');
        this.toggleBtn.setAttribute('aria-expanded', 'true');
        this.toggleBtn.setAttribute('title', 'Đóng menu sidebar');
      } else {
        if (!this.toggleBtn.querySelector('.fa-bars')) {
          this.toggleBtn.innerHTML = '<i class="fa-solid fa-bars"></i>';
        }
        this.toggleBtn.setAttribute('aria-label', 'Mở menu sidebar');
        this.toggleBtn.setAttribute('aria-expanded', 'false');
        this.toggleBtn.setAttribute('title', 'Mở menu sidebar');
      }
    },

    restoreSidebarState: function () {
      var self = this;
      var isClosed = sessionStorage.getItem('cookmate_sidebar_closed') === 'true' ||
                     sessionStorage.getItem('cookmate_sidebar_collapsed') === 'true';

      if (window.innerWidth >= 1024) {
        if (isClosed) {
          self.closeSidebar();
        } else {
          self.openSidebar();
        }
      } else {
        // Mobile mặc định đóng drawer
        self.closeSidebar();
      }

      // Khôi phục vị trí cuộn
      var savedScroll = sessionStorage.getItem('cookmate_sidebar_scroll');
      if (savedScroll && this.sidebar) {
        requestAnimationFrame(function () {
          self.sidebar.scrollTop = parseInt(savedScroll, 10) || 0;
        });
      }
    },

    /**
     * Theo dõi trạng thái panel ChefBot hoặc Mobile Nav bên trong iframe cùng nguồn
     * để phối hợp vị trí nút toggle trên mobile/tablet (< 1024px)
     */
    attachWebsiteIframeObserver: function () {
      var self = this;
      this.detachWebsiteIframeObserver();

      var frame = document.getElementById('adminWebsitePreviewFrame');
      if (!frame) return;

      if (!frame.dataset.shellLoadBound) {
        frame.dataset.shellLoadBound = '1';
        frame.addEventListener('load', function () {
          if (self.layout && self.layout.classList.contains('viewing-website')) {
            self.attachWebsiteIframeObserver();
          }
        });
      }

      try {
        var doc = frame.contentDocument || (frame.contentWindow && frame.contentWindow.document);
        if (!doc || !doc.body || typeof MutationObserver !== 'function') {
          this.syncWebsiteIframeOverlayState();
          return;
        }
        this._iframeObserver = new MutationObserver(function () {
          self.syncWebsiteIframeOverlayState();
        });
        this._iframeObserver.observe(doc.body, {
          attributes: true,
          attributeFilter: ['class'],
          subtree: true,
          childList: true
        });
        this.syncWebsiteIframeOverlayState();
      } catch (e) {}
    },

    detachWebsiteIframeObserver: function () {
      if (this._iframeObserver) {
        try { this._iframeObserver.disconnect(); } catch (e) {}
        this._iframeObserver = null;
      }
      if (this.toggleBtn) {
        this.toggleBtn.classList.remove('admin-sidebar-toggle-btn--top-dock');
        this.toggleBtn.style.left = '';
        this.toggleBtn.style.top = '';
      }
      try {
        var frame = document.getElementById('adminWebsitePreviewFrame');
        var doc = frame && (frame.contentDocument || (frame.contentWindow && frame.contentWindow.document));
        if (doc && doc.documentElement) {
          doc.documentElement.classList.remove('cm-admin-header-inset');
        }
      } catch (e) {}
    },

    /**
     * Căn chỉnh nút #sidebarToggleBtn ngay trên thanh Header Website cạnh logo CookMate
     * (không đè logo, menu-toggle, ChefBot panel hay mobile-nav trên mọi viewport)
     */
    syncWebsiteIframeOverlayState: function () {
      if (!this.toggleBtn) return;

      var frame = document.getElementById('adminWebsitePreviewFrame');
      var doc = null;
      var win = null;
      try {
        doc = frame && (frame.contentDocument || (frame.contentWindow && frame.contentWindow.document));
        win = frame && frame.contentWindow;
      } catch (e) {}

      var isViewingWebsite = !!(this.layout && this.layout.classList.contains('viewing-website'));
      var isFloating = this.toggleBtn.classList.contains('admin-sidebar-toggle-btn--floating');

      if (!isViewingWebsite || this.isSidebarOpen() || !isFloating) {
        this.toggleBtn.style.left = '';
        this.toggleBtn.style.top = '';
        if (doc && doc.documentElement) {
          doc.documentElement.classList.remove('cm-admin-header-inset');
        }
        return;
      }

      if (!doc || !doc.head || !doc.documentElement) return;

      try {
        var offsetStyle = doc.getElementById('cmAdminPreviewOffsetStyle');
        if (!offsetStyle) {
          offsetStyle = doc.createElement('style');
          offsetStyle.id = 'cmAdminPreviewOffsetStyle';
          offsetStyle.textContent =
            'html.cm-admin-header-inset .site-header .header-inner{padding-left:64px !important;}' +
            '@media (max-width:639px){html.cm-admin-header-inset .site-header .header-inner{padding-left:48px !important;}}';
          doc.head.appendChild(offsetStyle);
        }

        // Tạm gỡ inset để đo vị trí tự nhiên của logo / menu-toggle trong Header Website
        doc.documentElement.classList.remove('cm-admin-header-inset');

        var isCompact = window.innerWidth < 640;
        var btnW = isCompact ? 34 : 40;
        var btnH = isCompact ? 34 : 40;
        var edgeGap = isCompact ? 8 : 12;
        var logoGap = isCompact ? 6 : 12;

        var headerEl = doc.querySelector('.site-header');
        var headerRect = headerEl ? headerEl.getBoundingClientRect() : null;
        var headerH = headerRect && headerRect.height > 0 ? headerRect.height : (isCompact ? 60 : 72);
        var topPos = Math.max(6, Math.round((headerH - btnH) / 2));

        var menuToggle = doc.querySelector('.menu-toggle');
        var menuVisible = false;
        if (menuToggle && win) {
          var mtStyle = win.getComputedStyle(menuToggle);
          var mtRect = menuToggle.getBoundingClientRect();
          menuVisible = mtStyle.display !== 'none' && mtStyle.visibility !== 'hidden' && mtRect.width > 0;
        }
        var logoEl = doc.querySelector('.site-header .logo, .logo');
        var anchorEl = menuVisible ? menuToggle : logoEl;
        var anchorRect = anchorEl ? anchorEl.getBoundingClientRect() : null;

        if (!menuVisible && anchorRect && anchorRect.left >= (btnW + logoGap + edgeGap)) {
          // Đủ không gian tự nhiên bên trái logo (VD: 1366px, 1920px): đặt sát cạnh trái logo
          var idealLeft = Math.round(anchorRect.left - btnW - logoGap);
          this.toggleBtn.style.left = Math.max(edgeGap, idealLeft) + 'px';
          this.toggleBtn.style.top = topPos + 'px';
        } else {
          // Chiều rộng hẹp / Tablet / Mobile: đệm nhẹ padding-left cho .header-inner để nút Admin đứng cạnh logo/menu mà không che
          doc.documentElement.classList.add('cm-admin-header-inset');
          this.toggleBtn.style.left = edgeGap + 'px';
          this.toggleBtn.style.top = topPos + 'px';
        }
      } catch (e) {}
    },

    /**
     * LỖI A: XEM WEBSITE COOKMATE TẠI CHỖ (XÓA 100% 2 THANH DƯ THỪA)
     * Vùng bên phải hiển thị nguyên bản Website User: Bắt đầu ngay từ Header User đến Footer User!
     */
    toggleWebsitePreview: function (show, opts) {
      var self = this;
      var pushHistory = !opts || opts.pushHistory !== false;
      var previewContainer = document.getElementById('adminWebsitePreview');
      var viewWebsiteBtn = document.getElementById('btnViewWebsite');

      if (show) {
        if (!previewContainer) {
          previewContainer = this.createPreviewContainer();
        }

        // 1. ẨN HOÀN TOÀN THANH TIÊU ĐỀ ADMIN HEADER TRÊN ĐẦU
        if (this.adminHeader) {
          this.adminHeader.style.display = 'none';
        }

        // 2. Ẩn nội dung quản trị
        if (this.mainContent) {
          this.mainContent.style.display = 'none';
        }

        // 3. Hiển thị khung xem website chiếm trọn vẹn 100% chiều cao và chiều rộng
        previewContainer.style.display = 'flex';

        // Đánh dấu active trên sidebar
        document.querySelectorAll('.admin-sidebar__link').forEach(function (l) {
          l.classList.remove('active');
        });
        if (viewWebsiteBtn) viewWebsiteBtn.classList.add('active');

        // Thêm class viewing-website lên layout để điều chỉnh styling
        if (this.layout) this.layout.classList.add('viewing-website');

        // Hủy ChefBot ở shell cha để chỉ còn 1 ChefBot duy nhất trong iframe Website
        if (window.CookMateChefBot && typeof window.CookMateChefBot.destroy === 'function') {
          window.CookMateChefBot.destroy();
        } else {
          var pendingBotScript = document.getElementById('cmChefBotScript');
          if (pendingBotScript && !pendingBotScript.dataset.shellDestroyHooked) {
            pendingBotScript.dataset.shellDestroyHooked = '1';
            pendingBotScript.addEventListener('load', function () {
              if (self.layout && self.layout.classList.contains('viewing-website') &&
                  window.CookMateChefBot && typeof window.CookMateChefBot.destroy === 'function') {
                window.CookMateChefBot.destroy();
              }
            }, { once: true });
          }
        }

        // Cập nhật tham số URL ?view=website (không reload)
        if (pushHistory && window.location.search.indexOf('view=website') === -1) {
          history.pushState({ view: 'website' }, '', window.location.pathname + '?view=website');
        }

        // Đóng drawer trên mobile nếu đang mở (và đồng bộ nút toggle)
        if (window.innerWidth < 1024) {
          this.closeSidebar();
        } else {
          this.syncToggleButtonPlacement();
        }

        this.attachWebsiteIframeObserver();
      } else {
        this.detachWebsiteIframeObserver();

        // Đóng preview, khôi phục giao diện quản trị
        if (previewContainer) {
          previewContainer.style.display = 'none';
        }
        if (this.adminHeader) {
          this.adminHeader.style.display = '';
        }
        if (this.mainContent) {
          this.mainContent.style.display = '';
        }
        if (this.layout) {
          this.layout.classList.remove('viewing-website');
        }
        if (viewWebsiteBtn) {
          viewWebsiteBtn.classList.remove('active');
        }

        // Khôi phục active link theo trang hiện tại
        var currentPage = (window.location.pathname.split('/').pop() || 'index.html') + (window.location.search || '');
        this.updateActiveSidebarLink(currentPage);

        // Khôi phục ChefBot ở Admin shell
        if (window.CookMateChefBot && typeof window.CookMateChefBot.init === 'function') {
          window.CookMateChefBot.init();
        }

        // Xóa param ?view=website nếu có
        if (pushHistory && window.location.search.indexOf('view=website') !== -1) {
          var params = new URLSearchParams(window.location.search);
          params.delete('view');
          var nextSearch = params.toString();
          history.pushState(null, '', window.location.pathname + (nextSearch ? '?' + nextSearch : ''));
        }

        this.syncToggleButtonPlacement();
      }
    },

    /**
     * Tạo container nhúng website: TUYỆT ĐỐI KHÔNG CÓ BẤT KỲ TOOLBAR HAY TIÊU ĐỀ NÀO!
     */
    createPreviewContainer: function () {
      var container = document.createElement('div');
      container.id = 'adminWebsitePreview';
      container.className = 'admin-website-preview';
      // Chỉ chứa duy nhất 1 iframe toàn màn hình, tải từ Header User của index.html
      container.innerHTML = '<iframe id="adminWebsitePreviewFrame" src="../../index.html" title="CookMate Website User Preview"></iframe>';

      if (this.adminMain) {
        this.adminMain.appendChild(container);
      }
      return container;
    },

    /**
     * Cập nhật active link trên sidebar (không bao giờ đánh dấu #btnViewWebsite khi vào Admin index.html)
     */
    updateActiveSidebarLink: function (urlOrFile) {
      if (!this.sidebar) return;
      var cleanName = String(urlOrFile || 'index.html').split('#')[0].split('?')[0].split('/').pop() || 'index.html';
      var sidebarTarget = cleanName === 'review-recipe.html' ? 'approve-recipes.html' : cleanName;

      var links = this.sidebar.querySelectorAll('.admin-sidebar__link');
      links.forEach(function (l) {
        if (l.id === 'btnViewWebsite') {
          l.classList.remove('active');
          return;
        }
        var href = l.getAttribute('href');
        var hrefName = href ? href.split('#')[0].split('?')[0].split('/').pop() : '';
        if (hrefName && hrefName === sidebarTarget) {
          l.classList.add('active');
        } else {
          l.classList.remove('active');
        }
      });
    },

    /**
     * Dọn dẹp modal, listener và timer của trang hiện tại trước khi nạp trang con mới
     */
    cleanupCurrentPage: function () {
      if (typeof CookMateUI !== 'undefined' && CookMateUI._activeEscHandler) {
        try { document.removeEventListener('keydown', CookMateUI._activeEscHandler); } catch (e) {}
        CookMateUI._activeEscHandler = null;
      }

      var cmModal = document.getElementById('cookmate-modal');
      if (cmModal) {
        cmModal.remove();
      }

      var dynamicModals = document.getElementById('adminDynamicModals');
      var outsideModals = document.querySelectorAll('.modal-overlay, .modal, .admin-modal-overlay');
      outsideModals.forEach(function (node) {
        if (node.closest('.admin-content')) return;
        if (dynamicModals && dynamicModals.contains(node)) return;
        node.remove();
      });

      if (dynamicModals) {
        dynamicModals.innerHTML = '';
      }

      if (Array.isArray(this._pageCleanups) && this._pageCleanups.length) {
        this._pageCleanups.forEach(function (fn) {
          try { if (typeof fn === 'function') fn(); } catch (e) {}
        });
        this._pageCleanups = [];
      }

      if (Array.isArray(this._pageTimers) && this._pageTimers.length) {
        this._pageTimers.forEach(function (t) {
          try {
            if (t.type === 'interval') clearInterval(t.id);
            else clearTimeout(t.id);
          } catch (e) {}
        });
        this._pageTimers = [];
      }

      var sidebarActive = this.sidebar && this.sidebar.classList.contains('active');
      var mandatoryOverlay = document.getElementById('mandatoryPasswordChangeOverlay');
      if (!sidebarActive && !mandatoryOverlay) {
        document.body.style.overflow = '';
      }
    },

    syncDynamicHeadStyles: function (doc) {
      var headStyles = doc.head ? doc.head.querySelectorAll('style') : [];
      var cssText = Array.prototype.map.call(headStyles, function (el) {
        return el.textContent || '';
      }).join('\n').trim();

      var styleEl = document.getElementById('adminDynamicPageStyles');
      if (cssText) {
        if (!styleEl) {
          styleEl = document.createElement('style');
          styleEl.id = 'adminDynamicPageStyles';
          document.head.appendChild(styleEl);
        }
        styleEl.textContent = cssText;
      } else if (styleEl) {
        styleEl.textContent = '';
      }
    },

    /**
     * LỖI C: ĐIỀU HƯỚNG NỘI BỘ SPA KHÔNG RELOAD ADMIN SHELL
     */
    loadPageContent: async function (url, opts) {
      // Xác thực lại phiên Admin trước khi chuyển mục
      if (typeof window.checkAdminAuth === 'function' && !window.checkAdminAuth()) {
        return;
      }

      var pushToHistory = (opts && typeof opts === 'object') ? (opts.pushToHistory !== false) : (opts !== false);
      var navSeq = ++this._navSeq;
      if (this._abortController) {
        try { this._abortController.abort(); } catch (e) {}
      }
      var controller = typeof AbortController === 'function' ? new AbortController() : null;
      this._abortController = controller;

      var self = this;
      try {
        var fetchOpts = controller
          ? { signal: controller.signal, credentials: 'same-origin' }
          : { credentials: 'same-origin' };
        var res = await fetch(url, fetchOpts);
        if (!res.ok) throw new Error('HTTP ' + res.status);
        var html = await res.text();

        if (navSeq !== self._navSeq) return;

        var parser = new DOMParser();
        var doc = parser.parseFromString(html, 'text/html');

        // 0. Dọn dẹp trang cũ trước khi thay DOM
        self.cleanupCurrentPage();

        // 1. Đồng bộ <style> inline trong <head> (ví dụ translations.html)
        self.syncDynamicHeadStyles(doc);

        // 2. Cập nhật Title & data-admin-page
        if (doc.title) {
          document.title = doc.title;
        }
        if (doc.body && doc.body.dataset && doc.body.dataset.adminPage !== undefined) {
          document.body.dataset.adminPage = doc.body.dataset.adminPage;
        }

        // 3. Cập nhật Tiêu đề Admin Header & Các nút Action (bao gồm id/class của tiêu đề cho recipe-form/review-recipe)
        var newTitle = doc.querySelector('.admin-header__title');
        self.headerTitle = document.querySelector('.admin-header__title');
        if (newTitle && self.headerTitle) {
          if (newTitle.id) {
            self.headerTitle.id = newTitle.id;
          } else {
            self.headerTitle.removeAttribute('id');
          }
          self.headerTitle.className = newTitle.className;
          self.headerTitle.innerHTML = newTitle.innerHTML;
        }

        self.adminHeader = document.querySelector('.admin-header');
        var newActions = doc.querySelector('.admin-header__actions');
        var currentActions = self.adminHeader ? self.adminHeader.querySelector('.admin-header__actions') : null;
        if (newActions && self.adminHeader) {
          if (!currentActions) {
            currentActions = document.createElement('div');
            self.adminHeader.appendChild(currentActions);
          }
          if (newActions.id) {
            currentActions.id = newActions.id;
          } else {
            currentActions.removeAttribute('id');
          }
          currentActions.className = newActions.className;
          currentActions.innerHTML = newActions.innerHTML;
        } else if (!newActions && currentActions) {
          currentActions.remove();
        }

        // Bảo toàn vị trí #sidebarToggleBtn sau khi cập nhật header
        self.syncToggleButtonPlacement();

        // 4. Cập nhật Vùng nội dung chính (.admin-content)
        var newContent = doc.querySelector('.admin-content');
        self.mainContent = document.querySelector('.admin-content');
        if (newContent && self.mainContent) {
          var newStyleAttr = newContent.getAttribute('style');
          if (newStyleAttr) {
            self.mainContent.setAttribute('style', newStyleAttr);
          } else {
            self.mainContent.removeAttribute('style');
          }
          self.mainContent.innerHTML = newContent.innerHTML;
        }

        // 5. Cập nhật Modal động (bao gồm .admin-modal-overlay)
        var dynamicModals = document.getElementById('adminDynamicModals');
        if (!dynamicModals) {
          dynamicModals = document.createElement('div');
          dynamicModals.id = 'adminDynamicModals';
          document.body.appendChild(dynamicModals);
        }
        dynamicModals.innerHTML = '';
        var modals = doc.querySelectorAll('.modal-overlay, .modal, .admin-modal-overlay');
        modals.forEach(function (m) {
          if (m.closest('.admin-content')) return;
          if (m.parentElement && m.parentElement.closest('.modal-overlay, .modal, .admin-modal-overlay')) return;
          dynamicModals.appendChild(m.cloneNode(true));
        });

        // 6. Cập nhật active link trên sidebar
        self.updateActiveSidebarLink(url);

        // 7. Cập nhật URL trình duyệt qua History API (trước khi chạy script trang con để query params sẵn sàng)
        if (pushToHistory) {
          history.pushState({ page: url }, '', url);
        }

        // 8. Thực thi script của trang con (tự động chạy các hàm init mà không cần reload)
        self.executePageScripts(doc);

        // 9. Cập nhật số lượng công thức chờ duyệt trên badge nếu có
        if (typeof CookMateStorage !== 'undefined' && CookMateStorage.getPendingRecipes) {
          var sideBadge = document.getElementById('sidebarPendingBadge');
          if (sideBadge) {
            var count = CookMateStorage.getPendingRecipes().length;
            sideBadge.textContent = count;
            sideBadge.style.display = count > 0 ? 'inline-flex' : 'none';
          }
        }

        window.scrollTo(0, 0);
      } catch (err) {
        if ((err && err.name === 'AbortError') || navSeq !== self._navSeq) {
          return;
        }
        // Fallback an toàn cho môi trường file:// hoặc lỗi fetch
        console.warn('In-place navigation fallback to window.location:', err);
        window.location.href = url;
      } finally {
        if (self._abortController === controller) {
          self._abortController = null;
        }
      }
    },

    /**
     * Chạy script của trang con được load động với CSP nonce + DOMContentLoaded hoãn sau khi đánh giá hết script
     */
    executePageScripts: function (doc) {
      var self = this;
      var activeNonceEl = document.querySelector('script[nonce]');
      var activeNonce = activeNonceEl ? (activeNonceEl.nonce || activeNonceEl.getAttribute('nonce') || '') : '';
      var scripts = doc.body ? doc.body.querySelectorAll('script:not([src])') : [];
      if (!scripts.length) return;

      var origDocAdd = document.addEventListener;
      var origWinAdd = window.addEventListener;
      var origSetTimeout = window.setTimeout;
      var origSetInterval = window.setInterval;

      window._cmSpadomQueue = [];

      document.addEventListener = function (evt, fn, opts) {
        if (evt === 'DOMContentLoaded') {
          if (typeof fn === 'function') {
            window._cmSpadomQueue.push(fn);
          }
          return;
        }
        origDocAdd.call(document, evt, fn, opts);
        if (typeof fn === 'function') {
          self._pageCleanups.push(function () {
            document.removeEventListener(evt, fn, opts);
          });
        }
      };

      window.addEventListener = function (evt, fn, opts) {
        origWinAdd.call(window, evt, fn, opts);
        if (typeof fn === 'function') {
          self._pageCleanups.push(function () {
            window.removeEventListener(evt, fn, opts);
          });
        }
      };

      window.setTimeout = function () {
        var id = origSetTimeout.apply(window, arguments);
        self._pageTimers.push({ type: 'timeout', id: id });
        return id;
      };

      window.setInterval = function () {
        var id = origSetInterval.apply(window, arguments);
        self._pageTimers.push({ type: 'interval', id: id });
        return id;
      };

      try {
        scripts.forEach(function (s) {
          var code = s.textContent.trim();
          if (!code) return;
          try {
            var scriptEl = document.createElement('script');
            if (activeNonce) {
              scriptEl.setAttribute('nonce', activeNonce);
            }
            scriptEl.textContent = code;
            document.body.appendChild(scriptEl);
            scriptEl.remove();
          } catch (e) {
            console.error('Error executing dynamic page script:', e);
          }
        });

        // Chạy toàn bộ DOMContentLoaded callbacks trong khi shim listener/timer vẫn đang hoạt động
        var queue = Array.isArray(window._cmSpadomQueue) ? window._cmSpadomQueue.slice() : [];
        queue.forEach(function (cb) {
          try {
            cb.call(document);
          } catch (e) {
            console.error('Page script init error:', e);
          }
        });
      } finally {
        document.addEventListener = origDocAdd;
        window.addEventListener = origWinAdd;
        window.setTimeout = origSetTimeout;
        window.setInterval = origSetInterval;
        delete window._cmSpadomQueue;
      }
    },

    checkUrlParams: function () {
      var urlParams = new URLSearchParams(window.location.search);
      if (urlParams.get('view') === 'website') {
        this.toggleWebsitePreview(true, { pushHistory: false });
      }
    }
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () {
      AdminShell.init();
    });
  } else {
    AdminShell.init();
  }

  window.AdminShell = AdminShell;
})();

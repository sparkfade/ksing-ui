<template>
  <div class="ulayout">
    <header class="topbar" :inert="announcementVisible">
      <div class="logo">
        <svg viewBox="0 0 24 24" width="20" height="20">
          <path fill="var(--c-primary)" d="M13.6 3.5 5.5 13.6h5.2l-1.3 6.9 8.1-10.1h-5.2l1.3-6.9z" />
        </svg>
        <span>ksing-ui</span>
      </div>
      <nav class="user-nav" aria-label="用户导航">
        <RouterLink to="/my" exact-active-class="on">我的</RouterLink>
        <RouterLink to="/my/docs" exact-active-class="on">文档</RouterLink>
      </nav>
      <div class="spacer"></div>
      <ThemeToggle />
      <span class="uname">{{ auth.name }}</span>
      <Button small @click="doLogout">退出登录</Button>
    </header>

    <main class="umain" :class="{ dashboard: route.path === '/my' }" :inert="announcementVisible">
      <router-view />
    </main>
    <AnnouncementPopup v-model:visible="announcementVisible" />
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Button from '@/component/ui/Button.vue'
import AnnouncementPopup from '@/component/widget/AnnouncementPopup.vue'
import ThemeToggle from '@/component/widget/ThemeToggle.vue'
import { auth, logout } from '@/util/auth'

const router = useRouter()
const route = useRoute()
const announcementVisible = ref(false)

function doLogout() {
  logout()
  router.replace('/login')
}
</script>

<style scoped>
.ulayout {
  min-height: 100vh;
  display: flex;
  flex-direction: column;
}

.topbar {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 12px 22px;
  background: var(--c-card);
  border-bottom: 1px solid var(--c-border);
  position: sticky;
  top: 0;
  z-index: 10;
  transition: background-color 0.2s var(--ease), border-color 0.2s var(--ease);
}

.logo {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 16px;
  font-weight: 700;
  letter-spacing: 0.6px;
}

.spacer {
  flex: 1;
}

.user-nav { display: flex; gap: 4px; white-space: nowrap; }
.user-nav a { color: var(--c-text-dim); padding: 5px 8px; border-radius: var(--r-sm); }
.user-nav a:hover { background: var(--c-hover); }
.user-nav a.on { background: var(--c-primary-soft); color: var(--c-primary); }

.uname {
  color: var(--c-text-dim);
  font-size: 13.5px;
}

.umain {
  flex: 1;
  width: 100%;
  max-width: 780px;
  margin: 0 auto;
  padding: 24px 18px 56px;
}

.umain.dashboard { max-width: 1160px; }

@media (max-width: 767px) {
  .topbar {
    padding: 10px 14px;
    gap: 7px;
  }

  .user-nav a { padding-inline: 5px; }

  .uname {
    display: none;
  }

  .umain {
    padding: 16px 12px 56px;
  }
}
</style>

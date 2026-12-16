import { defineStore } from 'pinia'
import { api, json, type User } from './api'

export const useAuth = defineStore('auth', {
  state: () => ({ user: null as User | null }),
  actions: {
    async restore() {
      const token = sessionStorage.getItem('kb-token')
      if (!token) return
      const session = await api<{ token: string; user: User }>('/auth/department-session', { method: 'POST' })
      if (sessionStorage.getItem('kb-token') === token) {
        sessionStorage.setItem('kb-token', session.token)
        this.user = session.user
      }
    },
    async login(username: string, password: string) {
      const result = await api<{ user: User; token: string }>('/auth/login', json('POST', { username, password, follow_department: true }))
      sessionStorage.setItem('kb-token', result.token)
      this.user = result.user
    },
    logout() {
      sessionStorage.removeItem('kb-token')
      this.user = null
    },
  },
})

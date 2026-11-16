import { describe, it, expect } from 'vitest'
import { request, isActive } from './api'

describe('API contract', () => {
  it('shows server validation detail instead of silently returning an empty result', async () => {
    const fetcher = async () => new Response(JSON.stringify({detail:[{msg:'请选择品类'}]}),{status:422})
    await expect(request('/api/tasks', {}, fetcher as typeof fetch)).rejects.toThrow('请选择品类')
  })
  it('stops polling every terminal status', () => {
    expect(['SUCCEEDED','PARTIAL','FAILED','INTERRUPTED'].some(isActive)).toBe(false)
    expect(isActive('RUNNING')).toBe(true)
    expect(isActive('QUEUED')).toBe(true)
  })
})

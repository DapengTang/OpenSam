"""Read-only permission candidate lookup. Never changes the active CLI profile."""
import json
import subprocess


class DirectoryError(ValueError):
    pass


class Directory:
    def __init__(self, config, store):
        self.config, self.store = config, store

    def run(self, args, profile=None):
        cmd = [self.config.dingtalk.dws_path or 'dws']
        if profile:
            cmd += ['--profile', profile]
        try:
            result = subprocess.run(cmd + args + ['--format', 'json'], capture_output=True, text=True, timeout=15)
            data = json.loads(result.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise DirectoryError('通讯录查询失败，请检查 DWS 是否安装、登录有效及企业访问权限。') from exc
        if not isinstance(data, dict) or result.returncode or data.get('success') is False:
            raise DirectoryError('通讯录查询失败，请检查 DWS 登录状态及通讯录访问权限。')
        return data

    def organizations(self, platform):
        if platform != 'dingtalk':
            return []
        data = self.run(['profile', 'list'])
        rows = data.get('profiles', [])
        configured = self.config.dingtalk.profile
        return [dict(id=p['profile'], corp_id=p['corpId'], name=p.get('corpName') or p['corpId'],
                     current=p['profile'] == configured if configured else p.get('isOrgCurrent', False))
                for p in rows if p.get('profile') and p.get('corpId')]

    def search(self, platform, kind, query, organization='', *, personal=False):
        query = query.strip()
        if not query:
            raise DirectoryError('请输入用户名称或群名称。')
        if platform != 'dingtalk':
            entries = self.store.policy(platform)['users' if kind == 'user' else 'groups']
            return dict(items=[dict(id=e['id'], name=e.get('name', ''), corp_id=e.get('corp_id', ''),
                                    corp_name=e.get('corp_name', ''), detail='已保存名单') for e in entries
                               if query.casefold() in (e.get('name', '') + e['id']).casefold()][:50],
                        notice='飞书目前仅查询已保存名单；企业通讯录搜索尚未接入。')
        orgs = self.organizations(platform)
        candidates = [p for p in orgs if p['id'] == organization] if organization else [p for p in orgs if p['current']]
        if len(candidates) != 1:
            raise DirectoryError('请选择一个已登录的企业后再查询。')
        org = candidates[0]
        args = ['aisearch', 'person', '--query', query, '--dimension', 'name'] if kind == 'user' else ['chat', '+chat-search', '--query', query, '--limit', '50']
        data = self.run(args, org['id'])
        items, seen = [], set()
        for row in data.get('result' if kind == 'user' else 'chats', []):
            if kind == 'user':
                # Match the receiver's namespace: Stream staff ID vs DWS open ID.
                identity = (row.get('meta', {}).get('staffId') or row.get('userId')) if not personal and self.config.dingtalk.mode == 'stream' else row.get('openDingTalkId')
            else:
                identity = row.get('openConversationId')
            if not identity or str(identity) in seen:
                continue
            seen.add(str(identity))
            items.append(dict(id=str(identity), name=row.get('title') or row.get('name') or str(identity),
                              corp_id=org['corp_id'], corp_name=org['name'],
                              detail=row.get('snippet', '') if kind == 'user' else '群聊'))
        notice = '结果仅包含当前账号可访问的范围。'
        if data.get('hasMore') or data.get('partial') or len(items) > 50:
            notice = '结果尚未完整，请输入更具体的名称缩小范围。'
        return dict(items=items[:50], notice=notice)

export function displayId(key) {
  return String(key).replace(/^q[gu]_[0-9a-f]{16}_/, '');
}

export function robotLabel(key, platforms, adapters = []) {
  const match = /^q[gu]_([0-9a-f]{16})_/.exec(key);
  if (match) return platforms?.find(p => p.namespace === match[1])?.label || 'QQ 官方（离线）';
  if (String(key).startsWith('qu_')) return 'QQ 官方（旧记录）';
  const onebots = platforms?.filter(p => p.protocol === 'onebot') || [];
  if (adapters.length) return 'OneBot · ' + adapters.join('、');
  return onebots.length === 1 ? onebots[0].label : onebots.length ? 'OneBot · 共享' : 'OneBot（离线）';
}

export function robotQuery(value) {
  return value.startsWith('bot:') ? {platform: value.slice(4)} : {};
}

export function robotFilter(select, platforms, value, onChange) {
  const options = [new Option('全部机器人', 'all')];
  for (const key of ['onebot', 'official']) {
    for (const item of platforms || []) {
      if (item.protocol === key) options.push(new Option(item.label, 'bot:' + item.value));
    }
  }
  select.replaceChildren(...options);
  select.value = value;
  select.onchange = () => onChange(select.value);
}

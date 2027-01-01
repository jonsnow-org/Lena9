import React, { useState } from 'react';
import type { CreatorService } from '../types';

interface Props { services: CreatorService[]; onSave: (services: CreatorService[]) => Promise<void> | void; }

export const CreatorServicesEditor: React.FC<Props> = ({ services, onSave }) => {
  const [items, setItems] = useState<CreatorService[]>(services || []);
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');
  const [category, setCategory] = useState('');
  const [priceType, setPriceType] = useState<'fixed' | 'quote'>('quote');
  const [price, setPrice] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  const addService = () => {
    if (!title.trim() || !description.trim()) { setError('اكتب اسم الخدمة ووصفاً واضحاً لها.'); return; }
    const amount = Number(price);
    if (priceType === 'fixed' && (!price.trim() || !Number.isFinite(amount) || amount < 0 || amount > 100000)) { setError('أدخل سعراً استرشادياً بين 0 و100000 دولار، أو اختر الاتفاق على السعر.'); return; }
    if (items.length >= 8) { setError('يمكنك عرض 8 خدمات كحد أقصى.'); return; }
    const next: CreatorService = { id: 'service-' + Date.now(), title: title.trim().slice(0, 80), description: description.trim().slice(0, 500), category: category.trim().slice(0, 60), priceType, ...(priceType === 'fixed' ? { price: amount } : {}), active: true };
    setItems((current) => [...current, next]);
    setTitle(''); setDescription(''); setCategory(''); setPrice(''); setError('');
  };

  const save = async () => {
    setSaving(true); setError('');
    try { await onSave(items); }
    catch { setError('تعذر حفظ الخدمات. تحقق من الاتصال وحاول مجدداً.'); }
    finally { setSaving(false); }
  };

  return (
    <section className="rounded-3xl border border-teal-500/20 bg-white dark:bg-slate-900 p-5 space-y-4">
      <div><h4 className="font-extrabold text-sm text-slate-900 dark:text-white">خدماتي المعروضة للعملاء</h4><p className="mt-1 text-xs leading-5 text-slate-500 dark:text-slate-400">حوّل مقالاتك إلى معرض أعمال. السعر المضاف استرشادي فقط؛ العميل يبحث عنك في قسم «عن مهني» في Jobs، أما الحجز والتسوية فيتمان هناك بعد الاتفاق.</p></div>
      {items.length > 0 && <div className="space-y-2">{items.map((service) => <div key={service.id} className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 dark:border-slate-700 p-3"><div className="min-w-0 flex-1"><div className="font-bold text-xs text-slate-800 dark:text-slate-100">{service.title}</div><div className="mt-1 text-[11px] text-slate-500 line-clamp-2">{service.description}</div><div className="mt-1 text-[10px] font-bold text-teal-700 dark:text-teal-300">{service.priceType === 'fixed' ? 'سعر استرشادي: ' + Number(service.price || 0).toFixed(2) + ' USD' : 'السعر بالاتفاق'} · {service.active ? 'ظاهرة' : 'مخفية'}</div></div><div className="flex items-center gap-2"><button type="button" onClick={() => setItems((current) => current.map((x) => x.id === service.id ? { ...x, active: !x.active } : x))} className="rounded-lg border border-slate-300 dark:border-slate-600 px-2 py-1.5 text-[10px] font-bold">{service.active ? 'إخفاء' : 'إظهار'}</button><button type="button" onClick={() => setItems((current) => current.filter((x) => x.id !== service.id))} className="rounded-lg bg-rose-50 dark:bg-rose-950/30 px-2 py-1.5 text-[10px] font-bold text-rose-700 dark:text-rose-300">حذف</button></div></div>)}</div>}
      <div className="grid gap-2 sm:grid-cols-2"><input value={title} onChange={(e) => setTitle(e.target.value)} maxLength={80} placeholder="اسم الخدمة" className="rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-2 text-xs"/><input value={category} onChange={(e) => setCategory(e.target.value)} maxLength={60} placeholder="التخصص (اختياري)" className="rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-2 text-xs"/></div>
      <textarea value={description} onChange={(e) => setDescription(e.target.value)} maxLength={500} rows={3} placeholder="ما الذي تسلّمه للعميل؟ وما حدود الخدمة؟" className="w-full rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-2 text-xs"/>
      <div className="grid gap-2 sm:grid-cols-2"><select value={priceType} onChange={(e) => setPriceType(e.target.value as 'fixed' | 'quote')} className="rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-2 text-xs"><option value="quote">السعر بعد الاتفاق</option><option value="fixed">سعر استرشادي بالدولار</option></select>{priceType === 'fixed' && <input type="number" min="0" max="100000" step="0.5" value={price} onChange={(e) => setPrice(e.target.value)} placeholder="السعر بالدولار" className="rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50 dark:bg-slate-800 px-3 py-2 text-xs"/>}</div>
      {error && <p className="text-xs text-rose-600">{error}</p>}
      <div className="flex flex-wrap gap-2"><button type="button" onClick={addService} disabled={items.length >= 8} className="rounded-xl border border-teal-600 px-4 py-2 text-xs font-bold text-teal-700 dark:text-teal-300 disabled:opacity-40">إضافة خدمة</button><button type="button" onClick={save} disabled={saving} className="rounded-xl bg-teal-600 px-5 py-2 text-xs font-bold text-white disabled:opacity-50">{saving ? 'جارٍ الحفظ…' : 'حفظ الخدمات'}</button></div>
    </section>
  );
};

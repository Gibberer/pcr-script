"""Opt-in five-star upgrades with verified identity and item/currency receipts."""
import re
import time
import sqlite3
from contextlib import closing
import cv2 as cv
import numpy as np
from .character_equipment import open_character_memory
from .screen import EventUIError,normalized


def unlocked_stars(screen):
    hsv=cv.cvtColor(screen.image,cv.COLOR_BGR2HSV)
    count=0
    for x in (171,212,253,294,335):
        patch=hsv[318:350,x-12:x+12]
        colored=(patch[:,:,1]>100)&(patch[:,:,2]>160)
        gold=np.mean((patch[:,:,0]>12)&(patch[:,:,0]<38)&colored)
        blue=np.mean((patch[:,:,0]>90)&(patch[:,:,0]<125)&colored)
        count+=gold>.3 or blue>.3
    return int(count)


def star_maxed(screen):
    """The bloom page's own text; a six-star page's star row does not count as five."""
    return bool(screen.find('已才能开花至最高',(470,300,925,360))
                or screen.find('纯净记忆碎片',(470,105,925,160)))


def active_stars(screen):
    hsv=cv.cvtColor(screen.image,cv.COLOR_BGR2HSV)
    return sum(float(np.mean((hsv[318:350,x-12:x+12,0]>12)&(hsv[318:350,x-12:x+12,0]<38)
                             &(hsv[318:350,x-12:x+12,1]>100)&(hsv[318:350,x-12:x+12,2]>160)))>.3
               for x in (171,212,253,294,335))


def number(screen,roi):
    item=screen.find(r'[\d,]+',roi,exact=True)
    return int(normalized(item.text).replace(',','')) if item else None


def memory_fragment_text(screen, name, roi):
    """Read a shard label across OCR boxes, correcting the observed 千/干 glyph."""
    text=normalized(screen.text(roi))
    if normalized(name).startswith('千歌('):
        text=text.replace('干歌(', '千歌(')
    return text


def memory_fragment_visible(screen, name, roi, amount=None):
    label=normalized(name)+'的记忆碎片'
    if amount is not None:
        return bool(re.search(re.escape(label)+r'[×x]'+str(amount),
                              memory_fragment_text(screen,name,roi)))
    return label in memory_fragment_text(screen,name,roi)


def star_confirmation_ready(screen,required):
    """Check the exact cost and unlabeled shard icon on the final dialog."""
    cost=number(screen,(175,260,250,305))
    balance=number(screen,(315,260,420,305))
    # OCR may include the shard icon's small "1" before the multiplication
    # sign or a dot after it. The exact required integer must still match.
    material=screen.find(r'(?:1)?[×x][.·]?'+str(required),(55,355,150,415),exact=True)
    return bool(screen.find('消耗玛那',(45,250,155,310),exact=True)
                and screen.find('必要道具',(45,295,160,335),exact=True)
                and material and cost is not None and balance is not None
                and 0<cost<=balance
                and screen.blue_button(screen.find('才能开花',(480,445,710,510),exact=True)))


def star_result_step(screen):
    if screen.find('开花完成',(300,345,660,455),exact=True):
        return 'animation'
    if screen.find('才能开花完毕',(250,15,720,75),exact=True):
        button=screen.find('确认',(350,445,620,510),exact=True)
        return button if button else None
    return None


def star_upgrade_settled(screen, target, result_dismissed):
    return bool(result_dismissed and star_result_step(screen) is None
                and screen.find('角色强化',(40,0,250,65),exact=True)
                and unlocked_stars(screen)==target)


def purchase_receipt(screen,name,amount,cost,before,owned,read_small=None):
    if not screen.find('购买完毕',(250,105,710,175),exact=True):
        raise EventUIError('女神秘石购买完成标题未知')
    if not screen.find(r'消耗女神的秘石[×x]?'+str(cost)+r'(?!\d)',(360,180,590,225)):
        raise EventUIError('女神秘石购买回执价格不符')
    if not memory_fragment_visible(screen,name,(300,205,670,245),amount):
        raise EventUIError('女神秘石购买回执角色或数量不符')
    held_before=number(screen,(515,250,570,285))
    if held_before is None and read_small is not None:
        held_before=read_small(screen,(530,255,560,280))
    held_after=number(screen,(640,250,705,285))
    if held_after is None and read_small is not None:
        held_after=read_small(screen,(670,255,700,280))
    values=(held_before,held_after,
            number(screen,(480,285,580,325)),number(screen,(620,285,710,325)))
    if values!=(owned,owned+amount,before,before-cost):
        raise EventUIError('女神秘石购买回执碎片或余额变化不符')
    return dict(owned_after=values[1],after=values[3])


def settle_purchase_receipt(ui, screen, name, amount, cost, before, owned):
    """Wait for the purchase animation to expose stable text and balances."""
    for attempt in range(4):
        try:
            return screen, purchase_receipt(screen,name,amount,cost,before,owned,ui.number)
        except EventUIError:
            if attempt==3:
                raise
            time.sleep(.6)
            screen=ui.capture()


EXCESS_WARNING='购买数超过了特定强化所需的数量'


def excess_purchase_button(screen,amount,cost,before):
    """Continue a confirmed batch past the game's "more than a recipe needs" check.

    The warning only repeats the already-confirmed batch; it is continued
    only when its amount, cost and balance are exactly the planned ones.
    """
    if not screen.find(EXCESS_WARNING,(250,165,710,205)):
        return None
    values=(number(screen,(600,226,705,258)),number(screen,(420,256,490,288)),
            number(screen,(600,255,705,288)))
    if values!=(amount,cost,before):
        raise EventUIError('秘石购买超量提示的数量或价格不符，未购买')
    button=screen.find('继续购买',(560,345,700,400),exact=True)
    if button is None:
        raise EventUIError('秘石购买超量提示没有明确的继续按钮，未购买')
    return button


def price_tier_notice(screen,name):
    if not screen.find('确认所需的女神的秘石个数',(300,105,660,175),exact=True):
        return None
    body=memory_fragment_text(screen,name,(330,205,640,315))
    if not (normalized(name)+'的记忆碎片' in body
            and re.search(r'已购数量变为\d+',body)
            and re.search(r'单价\d+个',body)):
        raise EventUIError('秘石单价变化提示的角色或价格未知')
    button=screen.find('确认',(350,335,620,410),exact=True)
    if button is None:
        raise EventUIError('秘石单价变化提示没有明确确认按钮')
    return button


def five_star_shards(name,stars,owned,next_required,database='cache/redive_cn.db'):
    stars=int(stars)
    with closing(sqlite3.connect(database)) as connection:
        ids=[uid for uid,n in connection.execute('SELECT unit_id,unit_name FROM unit_data') if normalized(n)==normalized(name)]
        if len(ids)!=1:raise EventUIError('五星碎片需求无法唯一匹配角色')
        rows=dict(connection.execute('SELECT rarity,consume_num FROM unit_rarity WHERE unit_id=? AND rarity>? AND rarity<=5',(ids[0],stars)))
    if set(rows)!=set(range(stars+1,6)) or rows[stars+1]!=next_required:
        raise EventUIError('数据库升星碎片需求与当前页面不符')
    return max(0,sum(rows.values())-owned)


def reduce_purchase_amount(ui,screen,name,amount,missing):
    """Bring MAX down to the exact missing count using the labeled minus control."""
    while amount>missing:
        if not (screen.find('购买确认',(250,0,720,75),exact=True)
                and memory_fragment_visible(screen,name,(250,95,710,150))
                and screen.find('重置',(260,285,365,335),exact=True)
                and screen.find('MAX',(590,285,700,335),exact=True)):
            raise EventUIError('购买数量调整页面未知，未购买')
        ui.click((394,310))
        screen=ui.capture()
        new_amount=number(screen,(440,290,520,329))
        if new_amount is None:
            # Full-frame detection can omit a lone digit in the amount box.
            # The shared regional OCR still requires a confident exact number.
            new_amount=ui.number(screen,(440,290,520,329))
        if new_amount!=amount-1:
            raise EventUIError('购买数量递减未核实，未购买')
        amount=new_amount
    return screen,amount


def buy_shards(ui,name,missing,report,save,allow_amulets):
    if not allow_amulets:
        raise EventUIError('升星碎片不足，女神秘石兑换未授权')
    ui.expect_click('获取方法',(480,400,700,475),exact=True)
    ui.wait(lambda s:s.find('记忆碎片获取方法',(250,0,720,75),exact=True),'碎片获取方法')
    for _ in range(12):
        s=ui.capture()
        if not (s.find('记忆碎片获取方法',(250,0,720,75),exact=True)
                and memory_fragment_visible(s,name,(250,90,710,155))):
            raise EventUIError('碎片获取列表的角色或页面不明确')
        shop=s.find('女神的秘石商店',(250,285,710,450),exact=True)
        if shop:
            ui.click(shop)
            break
        ui.swipe((600,405),(600,300))
    else:
        raise EventUIError('碎片获取列表未找到女神的秘石商店')
    ui.wait(lambda s:s.find('商店',(40,0,200,65),exact=True),'秘石商店')
    buy_from_open_shop(ui,name,missing,report,save)


def buy_from_open_shop(ui,name,missing,report,save,*,total=None):
    """Buy a costume's memory fragments; total derives the gap from the dialog's count."""
    for batch in range(20):
        s=ui.capture()
        # Filter the shop by the exact base name, then verify the outfit on
        # the purchase dialog before touching its confirmation button.
        base=normalized(name).split('(')[0]
        ui.click((748,438));ui.click((510,438));ui.driver.input(base)
        from ..run_session import clock as time
        from .character_search import search_input_confirmation, commit_native_input
        # Android's edit strip covers the shop's bottom bar (2026-12-03 CN).
        # Commit it by its own 确定 before touching the bar underneath.
        deadline=time.monotonic()+5
        while True:
            time.sleep(1);s=ui.capture()
            confirm=search_input_confirmation(base,s,page='商店',page_area=(40,0,200,65))
            if not confirm or time.monotonic()>=deadline:break
            commit_native_input(ui,s,confirm)
        if search_input_confirmation(base,ui.capture(),page='商店',page_area=(40,0,200,65)):
            raise EventUIError('秘石商店搜索输入条未关闭，未购买')
        ui.click((210,440));s=ui.capture()
        candidates=[]
        for x in (330,500,670,840):
            if memory_fragment_visible(s,name,(x-75,205,x+75,248)):
                candidates.append(x)
        if len(candidates)!=1:raise EventUIError('秘石商店未唯一匹配所需衣装，未购买')
        ui.click((candidates[0],344))
        s=ui.wait(lambda s:s.find('购买确认',(250,0,720,75),exact=True),'碎片购买预览')
        if not memory_fragment_visible(s,name,(250,95,710,150)):
            raise EventUIError('碎片购买角色不符，未购买')
        before=number(s,(630,332,705,369))
        # Full-frame OCR omits a lone one-digit inventory value. Restrict the
        # retry to the confirmed numeric field, away from the 持有数 label.
        owned=number(s,(630,248,705,286))
        if owned is None:owned=ui.number(s,(675,254,700,279))
        if before is None or owned is None:raise EventUIError('秘石余额或碎片持有数不明确')
        if total is not None:
            missing=total-owned
            total=None
            if missing<=0:raise EventUIError('碎片已足够但仍缺材料，未购买')
        ui.expect_click('MAX',(590,285,700,335),exact=True);s=ui.capture()
        amount=number(s,(440,290,520,329))
        if amount is None:raise EventUIError('购买数量无法确认')
        if amount>missing:
            s,amount=reduce_purchase_amount(ui,s,name,amount,missing)
        cost=number(s,(420,332,480,369))
        if cost is None:
            # The orange single-digit total can be absent from full-frame
            # detection. Retry only the numeric cost field before purchase.
            cost=ui.number(s,(420,332,480,369))
        if amount is None or not 1<=amount<=missing or cost is None or not 0<cost<=before:
            raise EventUIError('碎片数量/总价/余额校验未通过')
        purchase=dict(name=name,amount=amount,cost=cost,before=before,owned_before=owned,status='pending',
                      evidence=str(ui.save('purchase_'+str(batch),s)))
        report['purchases'].append(purchase);save()
        ui.expect_click('确认',(480,450,700,510),exact=True)
        s=ui.wait(lambda s:s.find('购买完毕',(250,105,710,175),exact=True)
                  or s.find(EXCESS_WARNING,(250,165,710,205)),'秘石购买回执')
        if not s.find('购买完毕',(250,105,710,175),exact=True):
            button=excess_purchase_button(s,amount,cost,before)
            ui.save('purchase_excess_'+str(batch),s);ui.click(button)
            s=ui.wait(lambda s:s.find('购买完毕',(250,105,710,175),exact=True),'秘石购买回执')
        s,receipt=settle_purchase_receipt(ui,s,name,amount,cost,before,owned)
        purchase.update(status='confirmed',**receipt,evidence_after=str(ui.save('purchased_'+str(batch),s)))
        save();missing-=amount
        ui.expect_click('确认',(370,340,585,410),exact=True)
        def close_notice(frame):
            notice=price_tier_notice(frame,name)
            if notice:
                ui.save('price_tier_'+str(batch),frame)
                ui.click(notice)
        ui.wait(lambda frame:frame.find('商店',(40,0,200,65),exact=True)
                and not frame.find('确认所需的女神的秘石个数',(300,105,660,175),exact=True),
                '返回秘石商店',handle=close_notice)
        if missing==0:return
    raise EventUIError('碎片兑换达到分批保护上限')


def star_change_dialog_ready(frame):
    # The current-star label sits above the selected column: it is left for
    # active 3★ and central for active 4★.
    return bool(frame.find('★变更确认',(250,0,710,75),exact=True)
                and frame.find('现在的★',(200,85,870,145),exact=True))


def restore_unlocked_five(ui,name,report,save,*,screen=None):
    """Switch an already unlocked five-star unit; never unlock or buy stars."""
    s=screen if screen is not None else open_character_memory(ui,name)
    if s is None:
        raise EventUIError('星级切换的角色身份未确认')
    if unlocked_stars(s)!=5:return False
    current=active_stars(s)
    if current==5:return False
    if not re.search(re.escape(normalized(name))+r'的(?:纯净)?记忆碎片',
                     memory_fragment_text(s,name,(470,105,925,160))):
        raise EventUIError('星级切换的角色身份未确认')
    if current not in (3,4):raise EventUIError('当前生效星级未知，未切换')
    ui.click((34,98))
    dialog=ui.wait(star_change_dialog_ready,'星级变更')
    ui.click((780,146));dialog=ui.capture()
    button=dialog.find('变更',(480,450,710,515),exact=True)
    if not dialog.blue_button(button):raise EventUIError('五星星级变更按钮不可用')
    record=dict(name=name,before=current,target=5,cost=0,status='pending',
                evidence=str(ui.save('unlocked_star_change',dialog)))
    report.setdefault('star_changes',[]).append(record);save()
    ui.click(button)
    after=ui.wait(lambda frame:frame.find('角色强化',(40,0,250,65),exact=True)
                  and active_stars(frame)==5,'星级设置完成')
    record.update(status='confirmed',after=str(ui.save('unlocked_star_changed',after)));save()
    return True


def upgrade_to_five(ui,name,report,save,*,allow_amulets=False):
    report.update(name=name,purchases=[],upgrades=[],status='checking');save()
    for step in range(5):
        s=open_character_memory(ui,name)
        if s is None:raise EventUIError('培养页面未确认角色衣装')
        stars=unlocked_stars(s)
        if stars==5:
            restore_unlocked_five(ui,name,report,save,screen=s)
            report.update(status='complete',target=5);save();return
        if not 1<=stars<5:raise EventUIError('当前解锁星级无法确认，未升星')
        fraction=s.find(r'\d+/\d+',(710,253,835,293),exact=True)
        if fraction is None:raise EventUIError('升星所需碎片数量未知')
        owned,required=map(int,normalized(fraction.text).split('/'))
        if owned<required:
            needed=five_star_shards(name,stars,owned,required)
            buy_shards(ui,name,needed,report,save,allow_amulets)
            s=open_character_memory(ui,name)
            fraction=s.find(r'\d+/\d+',(710,253,835,293),exact=True) if s else None
            if fraction is None or int(normalized(fraction.text).split('/')[0])<required:
                raise EventUIError('碎片购买后持有数量未确认，未升星')
        before=str(ui.save(f'star_{stars}_before',s));ui.expect_click('才能开花',(700,400,930,475),exact=True)
        s=ui.wait(lambda s:s.find('才能开花确认|才能开花',(250,0,720,75)), '升星确认')
        # The exact final confirmation layout must show a single next-star
        # upgrade and resource cost; unfamiliar dialogs remain stopped.
        # The material icon has no OCR label on this confirmation page.  The
        # game prints only “×120” below it; compare that with the requirement
        # read on the character page immediately before opening the dialog.
        if not star_confirmation_ready(s,required):
            raise EventUIError('升星确认材料未完整显示，保留现场')
        record=dict(before=stars,target=stars+1,evidence=before,status='pending')
        report['upgrades'].append(record);save()
        ui.expect_click('确认|才能开花',(480,430,720,520),exact=True)
        animation_clicks=0
        result_clicks=0
        last_click=0.0
        def close(frame):
            nonlocal animation_clicks,result_clicks,last_click
            action=star_result_step(frame)
            now=time.monotonic()
            if now-last_click < 1.5:
                return
            if action=='animation' and animation_clicks<3:
                animation_clicks+=1
                last_click=now
                ui.click((480,420))
            elif action is not None and action!='animation' and result_clicks<3:
                result_clicks+=1
                last_click=now
                ui.click(action)
        ui.wait(lambda s:star_upgrade_settled(s,stars+1,result_clicks>0),
                '升星结果',timeout=60,handle=close)
        record['status']='confirmed';save()
    raise EventUIError('升至5星步骤超出边界')

"""Content checks shared by closure review and indexing of generated experience notes."""
import re
import unicodedata


GENERATED_FILENAME = re.compile(r"工单经验-(?:ticket|alarm)-[a-f0-9]{32}\.md")
PLACEHOLDER = re.compile(r"(?:已归档|已处理|已完成|已结单|已关闭|已解决|测试|占位符?|待补充|待填写|test|todo)+")
QUALITY_MESSAGE = "请填写能回答原问题的结论、处理方法或依据。只有状态或测试文字的记录可选择「仅适用本次」。"


def placeholder(body):
    text = unicodedata.normalize("NFKC", body).casefold()
    words = "".join(char for char in text if char.isalnum())
    return not words or PLACEHOLDER.fullmatch(words) is not None


# Copy only complete instructions whose vocabulary is known to be impersonal.
# Unknown names, identifiers and case details make the whole sentence ineligible.
_DRAFT_WORDS = """
报销 差旅 差旅费 费用 申请 申请人 员工 同事 出差 结束 后 前 自 起 收到 之日起
工作日 自然日 日 天 周 月 小时 分钟 个 内 以内 之前 之后 每 每月 当月 次月
须 需 应 应当 必须 需要 可 可以 不可 不得 无需 请 在 于 由 通过 到 向 将 把 按 按照
提交 填写 上传 附上 附 随附 提供 核对 审核 审批 办理 登记 留存 保存 归档 办结
发票 电子发票 支付凭证 付款凭证 支付 明细 清单 包括 包含 要求 准备 携带 原始 凭证 有效 合法 正式 纸质 电子 票据 附件 行程单 行程 记录
申请单 报销单 表单 材料 相关 所需 完整 清晰 原件 复印件 扫描件
财务部 财务 人事部 人事 人力资源部 行政部 行政 部门 负责人 直属 主管 经办人
系统 平台 入口 流程 审批单 申请表 线上 线下 办公 服务台 工单 服务 访问 登录 信息系统 自助 门户 邮件 通知 工作台 选择 点击 填报 查阅
请假 休假 年假 调休 加班 考勤 入职 离职 交接 采购 付款 合同 订单
账号 账户 权限 密码 重置 设备 故障 维修 报修 网络 访客 接待 预约 身份登记 来访 接待人 被访人 预约单 出入证 事由 事先
供应商 准入 营业执照 资质证明 验收 合格证明 采购单 盖章 签字 签署
制度 适用 期限 原则上 至少 最多 最迟 最晚 统一 一般 人员 转正 正式员工 试用期
并 并在 并由 或 或者 和 及 与 的 时 如 若 未 已 完成 后方可 及时 一并 同时
一 两 二 三 四 五 六 七 八 九 十 十五 三十
""".split()
_DRAFT_TOKEN = re.compile("|".join(sorted(_DRAFT_WORDS, key=len, reverse=True)) + r"|[0-9]{1,3}(?=\s*(?:个?工作日|个?自然日|天|日|小时|分钟|周|个月))|[\s，,、：:]")
_DRAFT_ACTION = re.compile("提交|填写|上传|随附|提供|审核|审批|办理|登记|留存|归档|报修|重置|需|应当|不得|包括|包含|要求|准备|携带|须")
_CASE_EXCEPTION = re.compile("特批|破例|例外|仅限本次|特殊情况|本次允许|仅此一次")


def reusable_draft(result, *identities):
    text = unicodedata.normalize("NFKC", result or "")
    if _CASE_EXCEPTION.search(text):
        return ""
    names = [unicodedata.normalize("NFKC", name).casefold() for name in identities if name]
    accepted = []
    for part in re.split(r"[。！？!?\n]+", text):
        part = part.strip()
        if (not _DRAFT_ACTION.search(part) or any(name in part.casefold() for name in names)
                or _DRAFT_TOKEN.sub("", part)):
            if re.search("适用|限于|前提|除外|条件|例外|特殊|情形|仅限|仅供|才可|如果|除非|只限", part):
                return ""
            continue
        if sum(map(len, accepted)) + len(part) + 1 > 1000:
            break
        accepted.append(part + "。")
    return "".join(accepted)

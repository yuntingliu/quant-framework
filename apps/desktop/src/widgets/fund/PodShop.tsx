import { useQuery } from "@tanstack/react-query"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { useLanguage } from "@/contexts/LanguageContext"
import { fetchPodShop } from "@/lib/podShopApi"
import { Widget } from "@/widgets/Widget"
import { MyFund } from "./MyFund"
import { SkillGame } from "./SkillGame"
import { TradingFloor } from "./TradingFloor"
import { Verdict } from "./Verdict"
import type { Translate } from "./format"
import "./PodShop.css"

export function PodShopWidget() {
  const { language } = useLanguage()
  const L: Translate = (zh, en) => language === "zh" ? zh : en
  const query = useQuery({ queryKey: ["pod-shop"], queryFn: fetchPodShop, staleTime: Infinity })
  return <Widget headerless loading={query.isLoading} error={query.error?.message} onRetry={() => void query.refetch()}>
    {query.data && <div className="pod-shop mx-auto max-w-7xl space-y-4 p-4" data-testid="pod-shop">
      <header><h2 className="text-base font-semibold">{L("多团队基金", "Pod Shop")}</h2>
        <p className="mt-1 max-w-prose text-xs text-muted-foreground">{L("十个策略团队共用一只基金。中央经理决定谁获得资金，并在内部撮合相反的交易。这里只做研究，不会下单。", "Ten strategy teams share one fund. A central desk decides who gets money and swaps opposite trades inside the fund. This is research only and places no orders.")}</p></header>
      <Tabs defaultValue="floor">
        <TabsList className="h-auto flex-wrap justify-start"><TabsTrigger value="floor">{L("交易大厅", "Trading floor")}</TabsTrigger><TabsTrigger value="mine">{L("组建自己的基金", "Build your own fund")}</TabsTrigger><TabsTrigger value="game">{L("本事还是运气？", "Skill or luck?")}</TabsTrigger><TabsTrigger value="verdict">{L("结论", "Verdict")}</TabsTrigger></TabsList>
        <TabsContent value="floor" className="mt-4"><TradingFloor data={query.data} L={L} /></TabsContent>
        {/* Stays mounted, so a run in progress survives a look at another tab. */}
        <TabsContent value="mine" forceMount className="mt-4 data-[state=inactive]:hidden"><MyFund L={L} /></TabsContent>
        <TabsContent value="game" className="mt-4"><SkillGame data={query.data} L={L} /></TabsContent>
        <TabsContent value="verdict" className="mt-4"><Verdict data={query.data} L={L} /></TabsContent>
      </Tabs>
    </div>}
  </Widget>
}

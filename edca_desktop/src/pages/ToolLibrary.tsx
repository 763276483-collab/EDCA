import { ArrowUpRight, BookOpen } from "lucide-react";
import "./ToolLibrary.css";

export default function ToolLibrary({onStudy}: {onStudy: () => void}) {
  return (
    <section className="tool-library">
      <div>
        <h1>工具库</h1>
        <p>选择一个工具，开始工作。</p>
        <div className="tool-cards">
          <button type="button" onClick={onStudy}>
            <span className="tool-symbol"><BookOpen size={26}/></span>
            <strong>学习工作台</strong>
            <span>阅读论文与笔记，划选原文提问，回看图解和历史问答。</span>
            <span className="tool-launch">打开工作台 <ArrowUpRight size={16}/></span>
          </button>
        </div>
      </div>
    </section>
  );
}

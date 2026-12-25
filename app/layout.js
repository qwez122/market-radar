import "./globals.css";

export const metadata = {
  title: "币安雷达",
  description: "公开行情雷达：精选、回踩、资金推动、异动与大盘盯盘，每 5 分钟刷新。",
};

export default function RootLayout({ children }) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}

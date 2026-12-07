import { FormEvent, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button, CunninghamProvider, Hero, HomeGutter, Input } from "@gouvfr-lasuite/ui-components";

import {
  chooseApiOrigin,
  findApiOrigin,
  forgetApiOrigin,
  getChosenApiOrigin,
  rememberLoginHint,
} from "../mail-domain";

export const MailDomainScreen = () => {
  const { t, i18n } = useTranslation();
  const [value, setValue] = useState("");
  const [searching, setSearching] = useState(false);
  const [notFound, setNotFound] = useState(false);

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    setSearching(true);
    setNotFound(false);
    const origin = await findApiOrigin(value);
    if (!origin) {
      setSearching(false);
      setNotFound(true);
      return;
    }
    chooseApiOrigin(origin);
    rememberLoginHint(value);
    window.location.reload();
  };

  return (
    <CunninghamProvider currentLocale={i18n.language}>
      <div className="app__home mail-domain-screen">
        <HomeGutter>
          <Hero
            logo={<img src="/images/white-label/app-logo-light.svg" alt={t("Messages Logo")} width={200} />}
            title={t("Simple and intuitive messaging")}
            banner="/images/banner-light.webp"
            subtitle={t("Enter your email address or your mail domain to find your server.")}
            mainButton={
              <form className="mail-domain-screen__form" onSubmit={(event) => void onSubmit(event)}>
                <Input
                  label={t("Email address or mail domain")}
                  type="text"
                  inputMode="email"
                  autoCapitalize="none"
                  autoCorrect="off"
                  autoComplete="email"
                  value={value}
                  onChange={(event) => setValue(event.target.value)}
                  disabled={searching}
                  state={notFound ? "error" : undefined}
                  text={notFound ? t("No mail server found for this domain.") : undefined}
                  fullWidth
                />
                <Button type="submit" disabled={searching || !value.trim()} fullWidth>
                  {searching ? t("Searching…") : t("Continue")}
                </Button>
              </form>
            }
          />
        </HomeGutter>
      </div>
    </CunninghamProvider>
  );
};

export const ChosenServer = () => {
  const { t } = useTranslation();
  const origin = getChosenApiOrigin();
  if (!origin) return null;

  return (
    <p className="mail-domain-screen__chosen">
      <span>{new URL(origin).host}</span>
      <Button variant="tertiary" size="small" onClick={() => void forgetApiOrigin()}>
        {t("Change")}
      </Button>
    </p>
  );
};

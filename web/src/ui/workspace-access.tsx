"use client";
import { createContext, useContext } from "react";
import type { PlantSection, PlantView } from "@/lib/routes";

type Capabilities = {
    manage: boolean;
    propose: boolean;
    keep: boolean;
    download: boolean;
    inbox: boolean;
    members: boolean;
    sections: readonly PlantSection[];
    production: readonly PlantView<"production">[];
    settings: readonly PlantView<"settings">[];
};

export function memberCapabilities(manage: boolean): Capabilities {
    return {
        manage,
        propose: !manage,
        keep: true,
        download: true,
        inbox: true,
        members: manage,
        sections: ["forecast", "production", "outages", "settings"],
        production: ["actuals", "comparison"],
        settings: ["configuration", "location", "reminders"],
    };
}

export const visitCapabilities: Capabilities = {
    manage: false,
    propose: false,
    keep: false,
    download: false,
    inbox: false,
    members: false,
    sections: ["forecast", "production", "settings"],
    production: ["comparison"],
    settings: ["configuration", "location"],
};

export const WorkspaceCapabilities = createContext(memberCapabilities(false));
export function useWorkspaceCapabilities() {
    return useContext(WorkspaceCapabilities);
}

export function useCanManageWorkspace() {
    return useWorkspaceCapabilities().manage;
}
